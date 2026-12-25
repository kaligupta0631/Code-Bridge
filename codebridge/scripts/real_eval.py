"""FR-E6: results on a real Java EE project, from its migration (cli.py migrate ... --maven --sandbox docker).

    python scripts/real_eval.py workspace/real/daytrader7 \
        --labels codebridge/evaluation/labels/daytrader7_dead_code.csv [--migrated workspace/migrated/daytrader7]
        [--resolve] [--out workspace/results]

Reports:
- dead code: findings with and without the Java EE analysis (`jee` feature); with hand labels, the
  precision of the findings (recall needs every method labelled, so it is not measured);
- compile rate: legacy classes kept by the plan that are in the migrated build, against those moved to
  manual/ (by rule or by compile errors);
- tests: the migrated project's surefire reports (smoke test: context loads, each servlet answers < 500),
  with the failing tests named;
- CVEs: the legacy project's declared dependencies (OSV-Scanner) and, with --resolve, every runtime
  dependency of the migrated build as Maven resolves it (Spring Boot manages most versions, which the
  pipeline's scan of the POM cannot see).
Writes real-<name>.json in --out.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codebridge.analysis.analyzers import ablation, build_call_graph, dead_code  # noqa: E402
from codebridge.analysis.javaparse import ingest  # noqa: E402
from codebridge.security.scanners import dependency_scan, osv_scan  # noqa: E402

DEP_LINE = re.compile(r"^\s+([\w.\-]+):([\w.\-]+):[\w\-]+:(?:[\w\-]+:)?([\w.\-]+):(compile|runtime)\b", re.M)


def findings(pm) -> set:
    dc = dead_code(pm, build_call_graph(pm))
    return {d["class"] for d in dc["dead_classes"]} | {f"{d['class']}.{d['method']}" for d in dc["dead_methods"]}


def dead_code_result(pm, labels: Path | None) -> dict:
    with_jee = findings(pm)
    with ablation("jee"):
        m1 = findings(pm)
    out = {"findings": len(with_jee), "findings_without_jee": len(m1)}
    if labels and labels.exists():
        lab = {r["finding"]: r["label"] for r in csv.DictReader(open(labels, encoding="utf-8"))}
        dead = {f for f, v in lab.items() if v == "dead"}
        out.update({"labelled": len(lab), "labelled_dead": len(dead),
                    "unlabelled_findings": sorted(with_jee - set(lab)),
                    "true_positives": len(with_jee & dead), "false_positives": sorted(with_jee - dead),
                    "precision": round(len(with_jee & dead) / len(with_jee), 4) if with_jee else None,
                    "precision_without_jee_at_most": round(len(m1 & dead) / len(m1), 4) if m1 else None})
    return out


def compile_result(pm, migrated: Path) -> dict:
    legacy = {Path(f).stem for f in pm.sources}
    build = {p.stem for p in (migrated / "src/main/java").rglob("*.java")} & legacy
    manual = {p.stem for p in (migrated / "manual").rglob("*.java")} & legacy if (migrated / "manual").exists() else set()
    total = len(build) + len(manual)
    return {"classes_migrated": total, "in_build": len(build), "manual": sorted(manual),
            "compile_rate": round(len(build) / total, 4) if total else None}


def test_result(migrated: Path) -> dict:
    """From the published job (job_state.json), else from surefire reports in target/."""
    state = migrated / "job_state.json"
    if state.exists():
        t = json.loads(state.read_text())["tests"]
        if t.get("tests_run"):
            run, failed = t["tests_run"], t["tests_failed"]
            return {"tests_run": run, "tests_failed": failed, "pass_rate": round((run - failed) / run, 4),
                    "runtime": t.get("maven_runtime", "local JDK"), "source": "job_state.json"}
    run = failed = 0
    failing = []
    for r in sorted(migrated.glob("target/surefire-reports/*.txt")):
        t = r.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+)", t):
            run, failed = run + int(m.group(1)), failed + int(m.group(2)) + int(m.group(3))
        failing += re.findall(r"^(\S+?)\s+Time elapsed: .*<<< (?:FAILURE|ERROR)!", t, re.M)
    return {"tests_run": run, "tests_failed": failed, "pass_rate": round((run - failed) / run, 4) if run else None,
            "failing": sorted(set(failing))}


def resolved_cves(migrated: Path) -> dict:
    mvn = shutil.which("mvn")
    if mvn is None:
        return {"status": "skipped: Maven not found"}
    with tempfile.TemporaryDirectory() as tmp:
        listing = Path(tmp) / "deps.txt"
        p = subprocess.run([mvn, "-q", "-B", "dependency:list", "-DincludeScope=runtime",
                            f"-DoutputFile={listing}"], cwd=migrated, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
        if p.returncode != 0 or not listing.exists():
            return {"status": "failed: mvn dependency:list", "tail": (p.stdout + p.stderr)[-1500:]}
        deps = sorted(set(DEP_LINE.findall(listing.read_text())))
        flat = Path(tmp) / "resolved"
        flat.mkdir()
        rows = "".join(f"<dependency><groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version>"
                       f"</dependency>" for g, a, v, _ in deps)
        (flat / "pom.xml").write_text(f"<project><modelVersion>4.0.0</modelVersion><groupId>x</groupId>"
                                      f"<artifactId>resolved</artifactId><version>1</version>"
                                      f"<dependencies>{rows}</dependencies></project>")
        found = osv_scan(flat)
    if found is None:
        return {"status": "skipped: OSV-Scanner unavailable", "artifacts": len(deps)}
    vulns = {f"{k[0]}:{k[1]}": vs for k, vs in found.items() if vs}
    sev = {}
    for vs in vulns.values():
        for v in vs:
            sev[v["severity"]] = sev.get(v["severity"], 0) + 1
    return {"status": "scanned", "artifacts": len(deps), "vulnerable": len(vulns),
            "advisories": sum(len(v) for v in vulns.values()),
            "unique_ids": len({v["id"] for vs in vulns.values() for v in vs}), "by_severity": sev,
            "by_artifact": {k: len(v) for k, v in sorted(vulns.items(), key=lambda x: -len(x[1]))}}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("project")
    ap.add_argument("--labels", type=Path)
    ap.add_argument("--migrated", type=Path)
    ap.add_argument("--resolve", action="store_true", help="scan the migrated build's resolved dependencies")
    ap.add_argument("--out", type=Path, default=Path("workspace/results"))
    a = ap.parse_args(argv)
    project = Path(a.project)
    migrated = a.migrated or Path("workspace/migrated") / project.name
    pm = ingest(project)
    legacy_deps = dependency_scan(project, pm)
    res = {"project": project.name, "modules": pm.modules, "classes": len(pm.classes),
           "methods": sum(len(c.methods) for c in pm.classes.values()),
           "dead_code": dead_code_result(pm, a.labels)}
    if migrated.exists():
        res["compile"] = compile_result(pm, migrated)
        res["tests"] = test_result(migrated)
    res["cves_legacy_declared"] = {"source": legacy_deps.get("source"),
                                   "dependencies": len(legacy_deps["dependencies"]),
                                   "cves": sum(len(d.get("cves", [])) for d in legacy_deps["dependencies"]),
                                   "unchecked": legacy_deps.get("unchecked", [])}
    if a.resolve and migrated.exists():
        res["cves_migrated_resolved"] = resolved_cves(migrated)
    a.out.mkdir(parents=True, exist_ok=True)
    path = a.out / f"real-{project.name}.json"
    path.write_text(json.dumps(res, indent=1))
    print(json.dumps(res, indent=1)[:4000])
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
