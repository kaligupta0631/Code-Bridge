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

from ..analysis.analyzers import build_call_graph, business_rules, dead_code, entry_points, risk_ranking, smells
from ..analysis.javaparse import ingest
from ..sandbox.check import golden_check, summary as golden_summary
from ..security.scanners import code_scan, dependency_scan
from ..transform.model_transformer import load_model
from ..transform.rule_based import transform_project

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
    events: Annotated[list, operator.add]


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
    if not meta:  # not a generated project: infer what the transformer needs
        pkgs = sorted({c.package for c in pm.classes.values()})
        base = re.sub(r"\.(web|service|dao|model|util)$", "", pkgs[0]) if pkgs else "app"
        meta = {"package": base, "domain": Path(s["project_dir"]).name, "entities": []}
    out = {"classes": len(pm.classes), "methods": sum(len(c.methods) for c in pm.classes.values()),
           "loc": sum(sum(1 for ln in t.splitlines() if ln.strip()) for t in pm.sources.values()),
           "java_version": pm.pom.get("java_version"), "dependencies": pm.pom.get("dependencies", []),
           "servlets": pm.web_entry_classes, "struts_actions": [t for _, t in pm.struts_actions],
           "jaxrs": [c.name for c in pm.classes.values() if "Path" in c.annotations],
           "class_list": [{"name": c.name, "layer": _layer(c, meta["package"]), "file": c.file,
                           "methods": len(c.methods)} for c in pm.classes.values()]}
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
    eps = sorted(entry_points(pm))
    return {"graph": {"nodes": g.number_of_nodes(), "edges": [[u, v] for u, v in g.edges()], "entry_points": eps},
            "events": ev("Dependency Graph", f"{g.number_of_nodes()} nodes, {g.number_of_edges()} edges, "
                                             f"{len(eps)} entry points")}


def risk_deadcode_agent(s: JobState):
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
    risk = s["risk"]
    feedback = " ".join(filter(None, [(s.get("gate1") or {}).get("comment"), (s.get("gate2") or {}).get("comment")]))
    keep = set(re.findall(r"keep\s+([A-Za-z_][\w.]*)", feedback, flags=re.I))
    dead_classes = [d for d in risk["dead_code"]["dead_classes"] if d["class"] not in keep]
    dead_methods = [d for d in risk["dead_code"]["dead_methods"]
                    if f"{d['class']}.{d['method']}" not in keep and d["class"] not in keep]
    dead_branches = risk["dead_code"]["dead_branches"]
    dead_cls_names = {d["class"] for d in dead_classes}
    rank = {r["class"]: r for r in risk["ranking"]}
    steps = []
    for c in s["ingestion"]["class_list"]:
        if c["name"] in dead_cls_names:
            continue
        r = rank.get(c["name"], {})
        steps.append({"class": c["name"], "layer": c["layer"], "target": TARGET.get(c["layer"], "review manually"),
                      "risk": r.get("level", "LOW"), "risk_score": r.get("risk", 0)})
    # leaves first (models, helpers), entry points last; inside a layer, lowest risk first
    steps.sort(key=lambda x: (LAYER_ORDER.get(x["layer"], 9), x["risk_score"]))
    plan = {"steps": steps, "remove_dead_classes": dead_classes, "remove_dead_methods": dead_methods,
            "remove_dead_branches": dead_branches, "kept_by_reviewer": sorted(keep),
            "target": "Spring Boot 3.3.5, Java 17, javax -> jakarta, constructor injection",
            "revision": (s.get("plan") or {}).get("revision", 0) + 1}
    return {"plan": plan, "events": ev("Migration Planner",
                                       f"plan v{plan['revision']}: {len(steps)} classes, remove "
                                       f"{len(dead_classes)} classes + {len(dead_methods)} methods"
                                       + (f"; keeping {', '.join(sorted(keep))} per reviewer" if keep else ""))}


def gate1_node(s: JobState):
    decision = interrupt({"gate": 1, "title": "Review the migration plan", "plan": s["plan"]})
    approved = bool(decision.get("approved"))
    return {"gate1": decision, "events": ev("Human Gate 1", ("APPROVED" if approved else "REJECTED")
                                            + f" by {decision.get('reviewer', 'reviewer')}"
                                            + (f": {decision.get('comment')}" if decision.get("comment") else ""))}


def transformation_agent(s: JobState):
    plan = s["plan"]
    analysis = {"classes": [{"name": c["name"], "file": c["file"]} for c in s["ingestion"]["class_list"]],
                "dead_code": {"dead_classes": plan["remove_dead_classes"], "dead_methods": plan["remove_dead_methods"],
                              "dead_branches": plan["remove_dead_branches"]}}
    model = load_model()
    res = transform_project(s["project_dir"], s["staging_dir"], analysis, s["meta"], model=model)
    how = "fine-tuned model + rule fallback" if model else "rule-based transformer (no trained model installed)"
    return {"transform": {"log": res["log"], "diffs": res["diffs"], "file_map": res["file_map"],
                          "model": res["model"], "engine": how},
            "events": ev("Code Transformation", f"{len(res['diffs'])} files rewritten using {how}")}


def security_agent(s: JobState):
    """OSV-Scanner (dependencies) and Semgrep (code) on the legacy and the migrated project, in
    parallel; each falls back to the offline table / built-in checks when its tool is missing."""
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
    try:
        out = subprocess.run([_mvn(), "-v"], capture_output=True, text=True, timeout=60)
        m = re.search(r"Java version: (\d+)", out.stdout)
        return out.returncode == 0 and m and int(m.group(1)) >= 17
    except Exception:
        return False


def test_sandbox_agent(s: JobState):
    legacy = ingest(s["project_dir"])
    modern = ingest(s["staging_dir"])
    # 1) static behaviour check: every business rule survives with the same resolved condition
    norm = lambda r: (r["class"], re.sub(r"\s+", "", r["condition_resolved"]), r["then"], r["else"])
    rb = {norm(r) for r in business_rules(legacy)}
    ra = {norm(r) for r in business_rules(modern)}
    lost = sorted(rb - ra)
    n_tests = sum(t.read_text().count("@Test") for t in Path(s["staging_dir"]).rglob("*Test.java"))
    res = {"rules_before": len(rb), "rules_after": len(ra), "rules_lost": [list(x) for x in lost],
           "characterization_tests": n_tests, "maven": "skipped"}
    # 2) sandbox run: compile + run all characterization tests on the migrated code
    if s.get("run_maven") and _maven_available():
        proc = subprocess.run([_mvn(), "-q", "-B", "test"], cwd=s["staging_dir"], capture_output=True, text=True,
                              timeout=900)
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
    msg = (f"rules preserved {len(ra & rb)}/{len(rb)}; {n_tests} characterization tests carried over; "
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
             f"{s['gate1'].get('reviewer', 'reviewer')}.", "", "## Result", "",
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
             f"Engine: {tr['engine']}.", "", "## Business rules recovered", ""]
    lines += [f"- `{r['class']}.{r['method']}` line {r['start_line']}: {r['statement']}" for r in rules]
    lines += ["", "## Transformation log", ""] + [f"- {l}" for l in tr["log"]]
    lines += ["", "## Open items for the reviewer", ""]
    lines += [f"- {f['rule']} in `{f['class']}` line {f['start_line']}" for f in sec["code_findings_after"]] or ["- none"]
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
                          "diffs": s["transform"]["diffs"], "security": s["security"], "tests": s["tests"]})
    approved = bool(decision.get("approved"))
    return {"gate2": decision, "events": ev("Human Gate 2", ("APPROVED" if approved else "REJECTED")
                                            + f" by {decision.get('reviewer', 'reviewer')}"
                                            + (f": {decision.get('comment')}" if decision.get("comment") else ""))}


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
    if s["tests"]["passed"] or s.get("retries", 0) >= MAX_RETRIES:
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


__all__ = ["build_graph", "Command", "pending_interrupt", "JobState", "job_config", "job_result", "job_status",
           "list_jobs", "sqlite_checkpointer"]
