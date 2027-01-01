"""CodeBridge multi-agent modernization pipeline (LangGraph state machine).

Nine agents share one JobState. Two human gates pause the graph with
`interrupt()`; the reviewer's decision resumes it with `Command(resume=...)`.
The checkpointer (SQLite, `workspace/checkpoints.sqlite`) stores the state after
every node, so a gate can wait for hours, the UI or CLI can restart, and the job
resumes exactly where it stopped (FR-O2).

    ingestion -> comprehension -> dependency_graph -> risk_deadcode -> planner
        -> GATE 1 (plan)  --reject--> planner
        -> transformation -> security_scan -> test_sandbox --fail, retries left--> transformation
        -> documentation -> GATE 2 (diff + security) --reject--> planner (then Gate 1 again)
        -> publish
"""
from __future__ import annotations

import json
import operator
import os
import re
import shutil
import sqlite3
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from ..analysis.analyzers import (also_needed, build_call_graph, business_rules, dead_code, entry_points,
                                  jee_entry_points, risk_ranking, smells)
from ..analysis.javaparse import ingest
from ..sandbox.check import golden_check, summary as golden_summary
from ..sandbox.runner import docker_available, docker_maven_test, isolated, maven
from ..security.scanners import code_scan, dependency_scan
from ..transform.model_transformer import compile_check, load_model, model_installed, unload_model
from ..transform.real_code import KIND_LAYER, KIND_TARGET, RENAMED_TYPES, classify, common_package, compile_quarantine, transform_real_project
from ..transform.rule_based import transform_project
from .feedback import read_comments

MAX_RETRIES = 3


class JobState(TypedDict, total=False):
    project_dir: str
    staging_dir: str
    output_dir: str
    meta: dict
    run_maven: bool
    run_sandbox: str  # off | auto | docker | local: golden-master record and replay (FR-V4, FR-V5)
    ingestion: dict
    comprehension: dict
    graph: dict
    risk: dict
    plan: dict
    gate1: dict
    transform: dict
    security: dict
    tests: dict
    docs: dict
    gate2: dict
    published: dict
    retries: int
    # experiments only (scripts/ablation.py, FR-E2/FR-E3): any of "risk", "security", "retries", "model",
    # "fallback" (model only: no rules for rejected drafts, no compile check). Gates stay on.
    ablate: list
    events: Annotated[list, operator.add]
    reviews: Annotated[list, operator.add]   # every gate decision, with the reviewer's time (FR-O5, FR-E7)


def ev(agent: str, msg: str) -> list:
    return [{"t": time.strftime("%H:%M:%S"), "agent": agent, "msg": msg}]


def _layer(c, pkg):
    sub = c.file.split(pkg.replace(".", "/") + "/", 1)[-1]
    return sub.split("/")[0]


# ----------------------------------------------------------------------------
# agents
# ----------------------------------------------------------------------------
def ingestion_agent(s: JobState):
    pm = ingest(s["project_dir"])
    meta = s.get("meta") or {}
    if not meta:  # a real project (FR-T8): no ground truth, any layout, maybe several modules
        meta = {"package": common_package(c.package for c in pm.classes.values()),
                "domain": Path(s["project_dir"]).name, "entities": [], "real": True}
    out = {"classes": len(pm.classes), "methods": sum(len(c.methods) for c in pm.classes.values()),
           "loc": sum(sum(1 for ln in t.splitlines() if ln.strip()) for t in pm.sources.values()),
           "java_version": pm.pom.get("java_version"), "dependencies": pm.pom.get("dependencies", []),
           "servlets": pm.web_entry_classes, "struts_actions": [t for _, t in pm.struts_actions],
           "jaxrs": [c.name for c in pm.classes.values() if "Path" in c.annotations],
           "class_list": [{"name": c.name, "layer": _layer(c, meta["package"]), "file": c.file,
                           "methods": len(c.methods)} for c in pm.classes.values()]}
    if meta.get("real"):
        out["modules"] = pm.modules
        for row, c in zip(out["class_list"], pm.classes.values()):
            row["kind"] = classify(c, pm.sources[c.file])
            row["layer"] = KIND_LAYER[row["kind"]]
    return {"ingestion": out, "meta": meta, "retries": 0,
            "events": ev("Ingestion", f"parsed {out['classes']} classes, {out['methods']} methods, "
                                      f"{out['loc']} LOC with tree-sitter")}


def comprehension_agent(s: JobState):
    pm = ingest(s["project_dir"])
    rules = business_rules(pm)
    summaries = {}
    for c in pm.classes.values():
        role = ("HTTP entry point (servlet)" if c.name in pm.web_entry_classes else
                "HTTP entry point (Struts action)" if c.name in [t for _, t in pm.struts_actions] else
                "HTTP entry point (JAX-RS)" if "Path" in c.annotations else
                "data object" if c.is_bean else
                "data access (JDBC)" if any(n in ("getConnection", "executeQuery", "prepareStatement")
                                             for m in c.methods for _, n, _ in m.calls) else
                "business logic" if any(r["class"] == c.name for r in rules) else "helper")
        n_rules = sum(1 for r in rules if r["class"] == c.name)
        summaries[c.name] = f"{role}; {len(c.methods)} methods" + (f"; {n_rules} business rules" if n_rules else "")
    return {"comprehension": {"business_rules": rules, "class_summaries": summaries},
            "events": ev("Comprehension", f"recovered {len(rules)} business rules from guarded branches")}


def dependency_graph_agent(s: JobState):
    pm = ingest(s["project_dir"])
    g = build_call_graph(pm)
    eps = sorted(entry_points(pm) | jee_entry_points(pm)[0])
    return {"graph": {"nodes": g.number_of_nodes(), "edges": [[u, v] for u, v in g.edges()], "entry_points": eps},
            "events": ev("Dependency Graph", f"{g.number_of_nodes()} nodes, {g.number_of_edges()} edges, "
                                             f"{len(eps)} entry points")}


def risk_deadcode_agent(s: JobState):
    if "risk" in s.get("ablate", []):
        return {"risk": {"dead_code": {"dead_classes": [], "dead_methods": [], "dead_branches": []}, "smells": [],
                         "ranking": [], "complexity": []},
                "events": ev("Risk & Dead-Code", "skipped (ablation): no dead code removed, no risk ranking")}
    pm = ingest(s["project_dir"])
    g = build_call_graph(pm)
    sm = smells(pm)
    dc = dead_code(pm, g)
    rk = risk_ranking(pm, g, sm)
    cc = [{"class": m.cls, "method": m.name, "cc": m.cc, "file": m.file, "start_line": m.start}
          for m in pm.all_methods()]
    return {"risk": {"dead_code": dc, "smells": sm, "ranking": rk, "complexity": cc},
            "events": ev("Risk & Dead-Code", f"{len(dc['dead_methods'])} dead methods, "
                                             f"{len(dc['dead_classes'])} dead classes, "
                                             f"{len(dc['dead_branches'])} dead branches, {len(sm)} smells")}


LAYER_ORDER = {"model": 0, "util": 1, "dao": 2, "service": 3, "web": 4}
TARGET = {"model": "unchanged POJO", "util": "plain helper (dead methods removed)",
          "dao": "@Repository with injected DataSource", "service": "@Service (rules kept byte-for-byte)",
          "web": "@RestController"}


def planner_agent(s: JobState):
    risk, parsed = s["risk"], []

    def needed(name):       # parsed once, and only when a reviewer keeps something
        if not parsed:
            pm = ingest(s["project_dir"])
            parsed.extend((pm, build_call_graph(pm)))
        return also_needed(*parsed, risk["dead_code"], name)

    keep, answers = read_comments(s.get("reviews") or [], risk, [c["name"] for c in s["ingestion"]["class_list"]], needed)
    dead_classes = [d for d in risk["dead_code"]["dead_classes"] if d["class"] not in keep]
    dead_methods = [d for d in risk["dead_code"]["dead_methods"]
                    if f"{d['class']}.{d['method']}" not in keep and d["class"] not in keep]
    dead_branches = [d for d in risk["dead_code"]["dead_branches"] if d["class"] not in keep]
    dead_cls_names = {d["class"] for d in dead_classes}
    rank = {r["class"]: r for r in risk["ranking"]}
    steps = []
    for c in s["ingestion"]["class_list"]:
        if c["name"] in dead_cls_names:
            continue
        r = rank.get(c["name"], {})
        target = KIND_TARGET[c["kind"]] if "kind" in c else TARGET.get(c["layer"], "review manually")
        steps.append({"class": c["name"], "layer": c["layer"], "target": target,
                      "risk": r.get("level", "LOW"), "risk_score": r.get("risk", 0)})
    # leaves first (models, helpers), entry points last; inside a layer, lowest risk first
    steps.sort(key=lambda x: (LAYER_ORDER.get(x["layer"], 9), x["risk_score"]))
    plan = {"steps": steps, "remove_dead_classes": dead_classes, "remove_dead_methods": dead_methods,
            "remove_dead_branches": dead_branches, "kept_by_reviewer": sorted(keep), "feedback": answers,
            "target": ("Spring Boot 3.3.5, Java 17, javax -> jakarta, container services mapped to Spring "
                       "(real project: classes kept, not rewritten into controllers)" if s["meta"].get("real") else
                       "Spring Boot 3.3.5, Java 17, javax -> jakarta, constructor injection"),
            "revision": (s.get("plan") or {}).get("revision", 0) + 1}
    return {"plan": plan, "events": ev("Migration Planner",
                                       f"plan v{plan['revision']}: {len(steps)} classes, remove "
                                       f"{len(dead_classes)} classes + {len(dead_methods)} methods"
                                       + (f"; keeping {', '.join(sorted(keep))} per reviewer" if keep else "")
                                       + (f"; {len(answers)} reviewer comment(s) answered in the plan"
                                          if answers else ""))}


def duration(seconds) -> str:
    if seconds is None:
        return "untimed"
    return f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.1f} min"


def gate_result(n: int, s: JobState, decision: dict) -> dict:
    """A gate's decision as state: the decision itself, one row in `reviews` and an event. The UI and the
    CLI time how long the reviewer had the gate open and pass it as `seconds` (None when not timed)."""
    approved = bool(decision.get("approved"))
    secs = decision.get("seconds")
    review = {"gate": n, "plan_revision": s["plan"]["revision"], "approved": approved,
              "reviewer": decision.get("reviewer") or "reviewer", "comment": decision.get("comment") or "",
              "seconds": None if secs is None else round(float(secs), 1), "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    msg = (("APPROVED" if approved else "REJECTED") + f" by {review['reviewer']}"
           + (f" after {duration(review['seconds'])}" if review["seconds"] is not None else "")
           + (f": {review['comment']}" if review["comment"] else ""))
    return {f"gate{n}": decision, "reviews": [review], "events": ev(f"Human Gate {n}", msg)}


def gate1_node(s: JobState):
    decision = interrupt({"gate": 1, "title": "Review the migration plan", "plan": s["plan"]})
    return gate_result(1, s, decision)


def transformation_agent(s: JobState):
    plan = s["plan"]
    analysis = {"classes": [{"name": c["name"], "file": c["file"]} for c in s["ingestion"]["class_list"]],
                "dead_code": {"dead_classes": plan["remove_dead_classes"], "dead_methods": plan["remove_dead_methods"],
                              "dead_branches": plan["remove_dead_branches"]}}
    retry = s.get("retries", 0) > 0
    if s["meta"].get("real"):
        return transform_real(s, analysis)
    ablate = s.get("ablate", [])
    # a retry after failed tests uses the rules only
    model = None if retry or "model" in ablate else load_model()
    strict = "fallback" not in ablate
    res = transform_project(s["project_dir"], s["staging_dir"], analysis, s["meta"], model=model, strict=strict)
    st = res["model"]
    used_model = model is not None
    if used_model:
        model = None
        unload_model()          # Maven and the sandbox need the memory more than the next job needs the speed
    if not used_model:
        how = "rule-based transformer" + (" (ablation: model off)" if "model" in ablate
                                          else " (retry after failed tests: rules only)" if retry and model_installed()
                                          else " (no trained model installed)")
        note = ""
    else:
        how = "fine-tuned model + rule fallback" if strict else "fine-tuned model only (no rule fallback)"
        if not strict:
            st["compile_check"] = {"status": "skipped (model only)", "reverted": []}
        elif st["model_used"] and _maven_available():
            st["compile_check"] = compile_check(s["staging_dir"], s["project_dir"], res, _mvn())
        elif st["model_used"]:
            st["compile_check"] = {"status": "skipped: Maven with JDK 17+ not found", "reverted": []}
        note = "; " + model_summary(st)
    return {"transform": {"log": res["log"], "diffs": res["diffs"], "file_map": res["file_map"],
                          "model": st, "engine": how},
            "events": ev("Code Transformation", f"{len(res['diffs'])} files rewritten using {how}{note}")}


def engine_line(tr: dict) -> str:
    st = tr.get("model", {})
    return tr["engine"] + (f": {model_summary(st)}" if st.get("model_used", 0) + st.get("fallback", 0) else "")


def model_summary(st: dict) -> str:
    """One line on what the model did (FR-D2: fallback rate)."""
    asked = st.get("model_used", 0) + st.get("fallback", 0)
    if not asked:
        return "model not used"
    why = ", ".join(f"{n} {r}" for r, n in sorted(st.get("reasons", {}).items(), key=lambda x: -x[1]))
    cc = st.get("compile_check", {}).get("status")
    return (f"model drafted {st['model_used']}/{asked} classes, fallback rate {st['fallback'] / asked:.0%}"
            + (f" ({why})" if why else "") + f"; {st.get('units', 0)} units in {st.get('seconds', 0):.0f}s"
            + (f"; compile check {cc}" if cc else ""))


def transform_real(s: JobState, analysis: dict) -> dict:
    """Real projects (FR-T8): the real-code rules, then compile and move what does not compile to manual/."""
    res = transform_real_project(s["project_dir"], s["staging_dir"], analysis, s["meta"])
    cq = {"status": "skipped: Maven with JDK 17+ not found"}
    if _maven_available():
        cq = compile_quarantine(s["staging_dir"], res, _mvn())
    manual = res["manual"]
    note = (f"{len(res['file_map']) - len(manual)}/{len(res['file_map'])} classes in the build, "
            f"{len(manual)} to manual/ ({sum(m['stage'] == 'rules' for m in manual)} by rule, "
            f"{sum(m['stage'] != 'rules' for m in manual)} by compile errors); compile: {cq['status']}")
    return {"transform": {"log": res["log"], "diffs": res["diffs"], "file_map": res["file_map"], "manual": manual,
                          "compile": {k: v for k, v in cq.items() if k != "tail"},
                          "model": res["model"], "engine": "real-project rules (T14-T24); model not used: "
                                                            "it was trained on generated layouts only"},
            "events": ev("Code Transformation", f"{len(res['diffs'])} files rewritten using the real-project "
                                                f"rules; {note}")}


def security_agent(s: JobState):
    """OSV-Scanner (dependencies) and Semgrep (code) on the legacy and the migrated project, in
    parallel; each falls back to the offline table / built-in checks when its tool is missing."""
    if "security" in s.get("ablate", []):
        return {"security": {"cves_before": [], "cves_after": [], "deps_before": [], "deps_after": [],
                             "unchecked_after": [], "code_findings_before": [], "code_findings_after": [],
                             "scanner": "skipped (ablation)"},
                "events": ev("Security Scan", "skipped (ablation): nothing scanned or reported")}
    legacy = ingest(s["project_dir"])
    modern = ingest(s["staging_dir"])
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(dependency_scan, s["project_dir"], legacy),
                pool.submit(dependency_scan, s["staging_dir"], modern),
                pool.submit(code_scan, s["project_dir"], legacy), pool.submit(code_scan, s["staging_dir"], modern)]
        before, after, code_before, code_after = (j.result() for j in jobs)
    cb = [c["id"] for d in before["dependencies"] for c in d["cves"]]
    ca = [c["id"] for d in after["dependencies"] for c in d["cves"]]
    sec = {"cves_before": cb, "cves_after": ca, "deps_before": before["dependencies"],
           "deps_after": after["dependencies"], "unchecked_after": after["unchecked"],
           "code_findings_before": code_before["findings"], "code_findings_after": code_after["findings"],
           "scanner": f"dependencies: {before['source']}; code: {code_before['source']}"}
    note = f" ({len(after['unchecked'])} parent-managed dependencies not checked)" if after["unchecked"] else ""
    return {"security": sec, "events": ev("Security Scan", f"CVEs {len(cb)} -> {len(ca)}{note}; code findings "
                                                           f"{len(code_before['findings'])} -> "
                                                           f"{len(code_after['findings'])}; {sec['scanner']}")}


def _mvn() -> str:
    # On Windows Maven is mvn.cmd, which subprocess cannot launch by bare name.
    return shutil.which("mvn") or "mvn"


def _maven_available():
    if isolated():
        return docker_available()   # server mode: Maven runs in a container, never on this machine
    try:
        out = subprocess.run([_mvn(), "-v"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        m = re.search(r"Java version: (\d+)", out.stdout)
        return out.returncode == 0 and m and int(m.group(1)) >= 17
    except Exception:
        return False


def test_sandbox_agent(s: JobState):
    legacy = ingest(s["project_dir"])
    modern = ingest(s["staging_dir"])
    # 1) static behaviour check: every business rule survives with the same resolved condition
    renames = RENAMED_TYPES if s["meta"].get("real") else {}

    def norm(r):
        out = [r["then"], r["else"]]
        for old, new in renames.items():
            out = [re.sub(rf"\b{old}\b", new, x) if x else x for x in out]
        return (r["class"], re.sub(r"\s+", "", r["condition_resolved"]), *out)

    manual = {m["class"] for m in s["transform"].get("manual", [])}
    rb_all = {norm(r) for r in business_rules(legacy)}
    rb = {r for r in rb_all if r[0] not in manual}   # rules in classes left for manual work are not checked
    ra = {norm(r) for r in business_rules(modern)}
    lost = sorted(rb - ra)
    n_tests = sum(t.read_text().count("@Test") for t in Path(s["staging_dir"]).rglob("*Test.java"))
    res = {"rules_before": len(rb), "rules_after": len(ra & rb), "rules_lost": [list(x) for x in lost],
           "rules_manual": len(rb_all) - len(rb), "characterization_tests": n_tests, "maven": "skipped"}
    # 2) sandbox run: compile + run all characterization tests on the migrated code
    if s.get("run_maven") and s["meta"].get("real") and s.get("run_sandbox", "off") != "off" and docker_available():
        # real projects: run on the target JDK 17 (newer local JDKs break libraries such as Artemis 2.33)
        shutil.rmtree(Path(s["staging_dir"]) / "target", ignore_errors=True)
        proc = docker_maven_test(s["staging_dir"])
        res["maven_runtime"] = "JDK 17 (Docker)"
    elif s.get("run_maven") and _maven_available():
        proc = maven(s["staging_dir"], "test", mvn=_mvn())
    else:
        proc = None
    if proc is not None:
        reports = list(Path(s["staging_dir"]).glob("target/surefire-reports/*.txt"))
        run = fail = 0
        for r in reports:
            for m in re.finditer(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+)", r.read_text()):
                run += int(m.group(1))
                fail += int(m.group(2)) + int(m.group(3))
        res["maven"] = "passed" if proc.returncode == 0 else "failed"
        res["tests_run"], res["tests_failed"] = run, fail
        res["maven_tail"] = (proc.stdout + proc.stderr)[-2000:]
    elif s.get("run_maven"):
        res["maven"] = "skipped: Maven with JDK 17+ not found"
    # 3) golden master: legacy app recorded, migrated app replayed, both on a seeded H2 database
    gm_ok = True
    if s.get("run_sandbox", "off") != "off":
        gm = res["golden_master"] = golden_check(s["project_dir"], s["staging_dir"], s["run_sandbox"],
                                                 log=lambda m: None)
        gm_ok = gm["status"].startswith("skipped") or (gm["status"] == "ran" and gm["rate"] == 1.0)
    ok = not lost and gm_ok and (res["maven"] == "passed" or res["maven"].startswith("skipped"))
    res["passed"] = bool(ok)
    manual_note = f" ({res['rules_manual']} more in manual/)" if res["rules_manual"] else ""
    msg = (f"rules preserved {len(ra & rb)}/{len(rb)}{manual_note}; {n_tests} characterization tests carried over; "
           f"maven: {res['maven']}" + (f" ({res.get('tests_run')} run, {res.get('tests_failed')} failed)"
                                       if 'tests_run' in res else ""))
    if "golden_master" in res:
        msg += "; " + golden_summary(res["golden_master"])
    return {"tests": res, "retries": s.get("retries", 0) + (0 if ok else 1), "events": ev("Test Gen + Sandbox", msg)}


def documentation_agent(s: JobState):
    p, t, sec, tr = s["plan"], s["tests"], s["security"], s["transform"]
    rules = s["comprehension"]["business_rules"]
    lines = [f"# Migration report: {s['meta'].get('domain', 'project')}", "",
             f"Target: {p['target']}. Plan revision {p['revision']}, approved at Gate 1 by "
             f"{s['gate1'].get('reviewer', 'reviewer')}"
             + (f" after {duration(s['gate1']['seconds'])} of review" if s["gate1"].get("seconds") is not None else "")
             + ".", "", "## Result", "",
             f"- Classes migrated: {len(p['steps'])}",
             f"- Dead code removed: {len(p['remove_dead_classes'])} classes, {len(p['remove_dead_methods'])} methods, "
             f"{len(p['remove_dead_branches'])} branches",
             f"- Business rules preserved: {t['rules_after']}/{t['rules_before']}",
             f"- Characterization tests: {t['characterization_tests']} (Maven: {t['maven']})",
             f"- Behaviour preservation: " + (golden_summary(t["golden_master"]) if "golden_master" in t
                                              else "golden master not run"),
             f"- Dependency CVEs: {len(sec['cves_before'])} before, {len(sec['cves_after'])} after",
             f"- Code findings for the reviewer: {len(sec['code_findings_after'])}",
             f"- Scanners: {sec.get('scanner', 'offline')}" + (
                 f"; versions managed by the parent POM were not checked: {', '.join(sec['unchecked_after'])}"
                 if sec.get("unchecked_after") else ""), "",
             f"Engine: {tr['engine']}." + (f" Model: {model_summary(tr['model'])}."
                                            if tr.get("model", {}).get("model_used", 0) + tr.get("model", {}).get(
                                                "fallback", 0) else ""), "", "## Business rules recovered", ""]
    lines += [f"- `{r['class']}.{r['method']}` line {r['start_line']}: {r['statement']}" for r in rules]
    lines += ["", "## Transformation log", ""] + [f"- {l}" for l in tr["log"]]
    lines += ["", "## Open items for the reviewer", ""]
    lines += [f"- {f['rule']} in `{f['class']}` line {f['start_line']}" for f in sec["code_findings_after"]] or ["- none"]
    if s["meta"].get("real"):
        cq, manual = tr.get("compile", {}), tr.get("manual", [])
        total = len(tr["file_map"])
        lines += ["", "## Real project: what is in the build", "",
                  f"- Modules merged into one Spring Boot project: {', '.join(s['ingestion'].get('modules', [])) or 'one'}",
                  f"- Classes in the build: {total - len(manual)}/{total} (compile: {cq.get('status', 'not run')}"
                  + (f", {cq.get('rounds')} rounds" if cq.get("rounds") else "") + ")",
                  f"- Tests: {t['maven']}" + (f", {t['tests_run'] - t['tests_failed']}/{t['tests_run']} pass"
                                              if t.get("tests_run") else "")
                  + (f" on {t['maven_runtime']}" if t.get("maven_runtime") else ""),
                  "", "## Manual work (moved to manual/, not compiled)", ""]
        lines += [f"- `{m['class']}` ({m['stage']}): {m['reason']}" for m in manual] or ["- none"]
        lines += ["", "## Endpoint changes", "",
                  "- Servlet, filter and listener URLs are unchanged; the context root is `/` (set "
                  "`server.servlet.context-path` to keep the old one).",
                  "- JNDI names resolve to Spring beans through `SpringContext.lookup` (JMS destinations by name)."]
    else:
        lines += ["", "## Endpoint changes", "",
                  "- Struts `*.do` URLs map to the same path without `.do`.",
                  "- JAX-RS resources keep their paths under the Spring context root (no `/api` prefix)."]
    routes = [r for r in t.get("golden_master", {}).get("routes", []) if r["legacy"] != r["modern"]]
    if routes:
        lines += ["", "| Legacy URL | New URL |", "| --- | --- |"]
        lines += [f"| `{r['legacy']}{'/...' if r['prefix'] else ''}` | `{r['modern']}{'/...' if r['prefix'] else ''}` |"
                  for r in routes]
    mism = t.get("golden_master", {}).get("preservation", {}).get("mismatches", [])
    if mism:
        lines += ["", "## Golden-master differences", ""]
        lines += [f"- `{x['id']}` {x['endpoint']}: expected {x['expected']['status']} `{x['expected']['body'][:80]}`, "
                  f"got {x['actual']['status']} `{x['actual']['body'][:80]}`" for x in mism]
    md = "\n".join(lines) + "\n"
    Path(s["staging_dir"], "MIGRATION.md").write_text(md)
    return {"docs": {"markdown": md}, "events": ev("Documentation", "wrote MIGRATION.md")}


def gate2_node(s: JobState):
    decision = interrupt({"gate": 2, "title": "Review code diff, security scan and tests",
                          "diffs": s["transform"]["diffs"], "security": s["security"], "tests": s["tests"],
                          "engine": engine_line(s["transform"])})
    return gate_result(2, s, decision)


def publish_node(s: JobState):
    out = Path(s["output_dir"])
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(s["staging_dir"], out, ignore=shutil.ignore_patterns("target"))
    Path(out, "job_state.json").write_text(json.dumps(
        {k: v for k, v in s.items() if k in ("plan", "gate1", "gate2", "security", "tests", "events")},
        indent=2, default=str))
    z = shutil.make_archive(str(out), "zip", root_dir=out)
    return {"published": {"dir": str(out), "zip": z}, "events": ev("Orchestrator", f"published {z}")}


# ----------------------------------------------------------------------------
# graph
# ----------------------------------------------------------------------------
def after_gate1(s: JobState):
    return "transformation" if s["gate1"].get("approved") else "planner"


def after_tests(s: JobState):
    # a retry falls back from model drafts to the rules; real projects use the rules only, so it would repeat
    if s["tests"]["passed"] or s.get("retries", 0) >= MAX_RETRIES or s["meta"].get("real") \
            or "retries" in s.get("ablate", []):
        return "documentation"
    return "transformation"


def after_gate2(s: JobState):
    return "publish" if s["gate2"].get("approved") else "planner"


def build_graph(checkpointer=None):
    g = StateGraph(JobState)
    g.add_node("ingestion", ingestion_agent)
    g.add_node("comprehension", comprehension_agent)
    g.add_node("dependency_graph", dependency_graph_agent)
    g.add_node("risk_deadcode", risk_deadcode_agent)
    g.add_node("planner", planner_agent)
    g.add_node("gate1", gate1_node)
    g.add_node("transformation", transformation_agent)
    g.add_node("security_scan", security_agent)
    g.add_node("test_sandbox", test_sandbox_agent)
    g.add_node("documentation", documentation_agent)
    g.add_node("gate2", gate2_node)
    g.add_node("publish", publish_node)
    g.add_edge(START, "ingestion")
    g.add_edge("ingestion", "comprehension")
    g.add_edge("comprehension", "dependency_graph")
    g.add_edge("dependency_graph", "risk_deadcode")
    g.add_edge("risk_deadcode", "planner")
    g.add_edge("planner", "gate1")
    g.add_conditional_edges("gate1", after_gate1, ["transformation", "planner"])
    g.add_edge("transformation", "security_scan")
    g.add_edge("security_scan", "test_sandbox")
    g.add_conditional_edges("test_sandbox", after_tests, ["documentation", "transformation"])
    g.add_edge("documentation", "gate2")
    g.add_conditional_edges("gate2", after_gate2, ["publish", "planner"])
    g.add_edge("publish", END)
    return g.compile(checkpointer=checkpointer if checkpointer is not None else sqlite_checkpointer())


# ----------------------------------------------------------------------------
# jobs (FR-O2): checkpoints in SQLite, so paused jobs survive a restart
# ----------------------------------------------------------------------------
def checkpoint_path() -> Path:
    return Path(os.environ.get("CODEBRIDGE_CHECKPOINTS", "workspace/checkpoints.sqlite"))


def sqlite_checkpointer(path: str | Path | None = None) -> SqliteSaver:
    path = Path(path or checkpoint_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    saver = SqliteSaver(sqlite3.connect(str(path), check_same_thread=False))
    saver.setup()
    return saver


def job_config(thread_id: str | None = None) -> dict:
    return {"configurable": {"thread_id": thread_id or str(uuid.uuid4())}}


def job_result(graph, cfg) -> dict:
    """The job's saved state in the shape `graph.invoke` returns (with `__interrupt__` at a gate)."""
    snap = graph.get_state(cfg)
    res = dict(snap.values)
    if snap.interrupts:
        res["__interrupt__"] = list(snap.interrupts)
    return res


def job_status(graph, cfg) -> dict:
    snap = graph.get_state(cfg)
    v = snap.values
    if snap.interrupts:
        status = f"waiting at gate {snap.interrupts[0].value.get('gate')}"
    elif v.get("published"):
        status = "published"
    elif snap.next:
        status = f"unfinished, next: {snap.next[0]}"   # running now, or the process ended mid-run (resume continues)
    else:
        status = "finished"
    return {"thread_id": cfg["configurable"]["thread_id"], "project_dir": v.get("project_dir", ""),
            "project": Path(v.get("project_dir", "")).name, "status": status, "updated": snap.created_at or "",
            "next": list(snap.next)}


def list_jobs(graph) -> list[dict]:
    """Every job in the checkpointer, most recently updated first."""
    saver = graph.checkpointer
    if isinstance(saver, SqliteSaver):
        with saver.lock:
            ids = [r[0] for r in saver.conn.execute("SELECT DISTINCT thread_id FROM checkpoints")]
    else:
        ids = list(dict.fromkeys(t.config["configurable"]["thread_id"] for t in saver.list(None)))
    jobs = [job_status(graph, job_config(i)) for i in ids]
    return sorted(jobs, key=lambda j: j["updated"], reverse=True)


def pending_interrupt(result):
    intr = result.get("__interrupt__") if isinstance(result, dict) else None
    return intr[0].value if intr else None


__all__ = ["build_graph", "Command", "duration", "pending_interrupt", "JobState", "job_config", "job_result", "job_status",
           "list_jobs", "sqlite_checkpointer"]
