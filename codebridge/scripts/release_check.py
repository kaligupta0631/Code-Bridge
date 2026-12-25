"""Release check for generated projects (FR-G14). A project is released only if:

  1. `mvn package` passes with `--release 8` (Java 8 API; tests run as part of package),
  2. every characterization test in the ground truth ran and passed,
  3. our cyclomatic complexity equals lizard's (and the ground truth's) on every method.

It also checks that every ground-truth span lies inside its file (label consistency).

  python scripts/release_check.py workspace/dataset              # every project in manifest.json
  python scripts/release_check.py --seeds 0-4 --size medium [--difficulty hard]  # generate, then check
  python scripts/release_check.py workspace/dataset --jobs 4 --no-maven

Writes release_report.json and release_report.csv next to the projects. Exit code 1 if any fails.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codebridge.analysis.run import analyze  # noqa: E402
from codebridge.generator.generate import DEFAULT_DIFFICULTY, DEFAULT_SIZE, DIFFICULTIES, SIZES, generate  # noqa: E402

MVN = shutil.which("mvn") or "mvn"   # on Windows this resolves mvn.cmd


def maven_package(project: Path, timeout: int) -> dict:
    t0 = time.time()
    try:
        proc = subprocess.run([MVN, "-B", "-q", "-Dmaven.compiler.release=8", "package"], cwd=project,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        rc, tail = proc.returncode, (proc.stdout + proc.stderr)[-1500:]
    except subprocess.TimeoutExpired:
        rc, tail = -1, f"timeout after {timeout}s"
    run = fail = 0
    for r in project.glob("target/surefire-reports/*.txt"):
        for m in re.finditer(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+)", r.read_text()):
            run += int(m.group(1))
            fail += int(m.group(2)) + int(m.group(3))
    return {"mvn_exit": rc, "tests_run": run, "tests_failed": fail, "mvn_seconds": round(time.time() - t0, 1),
            "mvn_tail": tail if rc else ""}


def static_checks(project: Path, gt: dict) -> dict:
    a = analyze(project)
    ours = {(m["file"], m["start_line"]): m["cc"] for m in a["methods"]}
    lz = a.get("lizard_cc", {})
    cc_bad = []
    for m in gt["methods"]:
        k = (m["file"], m["start_line"])
        if ours.get(k) != m["cyclomatic_complexity"] or lz.get(f"{k[0]}:{k[1]}") != m["cyclomatic_complexity"]:
            cc_bad.append(f"{m['class']}.{m['method']}: gt={m['cyclomatic_complexity']} ours={ours.get(k)} "
                          f"lizard={lz.get(f'{k[0]}:{k[1]}')}")
    span_bad = []
    lengths = {}
    for key in ("methods", "dead_code", "smells", "business_rules"):
        for item in gt[key]:
            f = item["file"]
            if f not in lengths:
                p = project / f
                lengths[f] = len(p.read_text().splitlines()) if p.exists() else -1
            if not (1 <= item["start_line"] <= item["end_line"] <= lengths[f]):
                span_bad.append(f"{key}: {f}:{item['start_line']}-{item['end_line']}")
    return {"methods": len(gt["methods"]), "cc_mismatches": cc_bad, "span_errors": span_bad}


def check(project: Path, run_maven: bool, timeout: int) -> dict:
    gt = json.loads((project / "ground_truth.json").read_text())
    row = {"project": project.name, "loc_main": gt["meta"]["loc_main"],
           "expected_tests": len(gt["characterization_tests"])}
    row.update(static_checks(project, gt))
    if run_maven:
        row.update(maven_package(project, timeout))
    reasons = []
    if row["cc_mismatches"]:
        reasons.append(f"{len(row['cc_mismatches'])} CC mismatches")
    if row["span_errors"]:
        reasons.append(f"{len(row['span_errors'])} ground-truth spans out of range")
    if run_maven:
        if row["mvn_exit"] != 0:
            reasons.append("mvn package failed")
        if row["tests_failed"]:
            reasons.append(f"{row['tests_failed']} tests failed")
        if row["tests_run"] != row["expected_tests"]:
            reasons.append(f"ran {row['tests_run']} of {row['expected_tests']} characterization tests")
    row["released"] = not reasons
    row["reasons"] = reasons
    return row


def main():
    ap = argparse.ArgumentParser(description="FR-G14 release check")
    ap.add_argument("dataset", nargs="?", help="folder with manifest.json (or with *-legacy-* projects)")
    ap.add_argument("--seeds", help="generate these seeds first, e.g. 0-4")
    ap.add_argument("--size", choices=list(SIZES), default=DEFAULT_SIZE)
    ap.add_argument("--difficulty", choices=list(DIFFICULTIES), default=DEFAULT_DIFFICULTY)
    ap.add_argument("--out", default="workspace/release")
    ap.add_argument("--jobs", type=int, default=3, help="Maven builds in parallel")
    ap.add_argument("--timeout", type=int, default=900, help="seconds per Maven build")
    ap.add_argument("--no-maven", action="store_true", help="static checks only")
    a = ap.parse_args()

    if a.seeds:
        lo, hi = map(int, a.seeds.split("-"))
        root = Path(a.out)
        projects = [generate(s, root, size=a.size, difficulty=a.difficulty)[0] for s in range(lo, hi + 1)]
    elif a.dataset:
        root = Path(a.dataset)
        mf = root / "manifest.json"
        projects = ([root / p["dir"] for p in json.loads(mf.read_text())["projects"]] if mf.exists()
                    else sorted(p for p in root.glob("*-legacy-*") if (p / "ground_truth.json").exists()))
    else:
        ap.error("give a dataset folder or --seeds")
    run_maven = not a.no_maven
    if run_maven and not shutil.which("mvn"):
        ap.error("mvn not found on PATH (use --no-maven for static checks only)")

    print(f"checking {len(projects)} projects" + (f" with Maven ({a.jobs} in parallel)" if run_maven else ""))

    def show(row):
        status = "RELEASED" if row["released"] else "REJECTED " + "; ".join(row["reasons"])
        tests = f" tests {row['tests_run']}/{row['expected_tests']}" if run_maven else ""
        retried = " (retried)" if row.get("retried") else ""
        print(f"  {row['project']:40s} LOC={row['loc_main']:5d}{tests}  {status}{retried}")

    # The first build runs alone so that plugin downloads do not race in ~/.m2 (parallel Maven
    # processes writing the same *.lastUpdated files fail with "used by another process").
    rows = [check(projects[0], run_maven, a.timeout)] if projects else []
    for r in rows:
        show(r)
    with ThreadPoolExecutor(max_workers=a.jobs if run_maven else 1) as pool:
        for row in pool.map(lambda p: check(p, run_maven, a.timeout), projects[1:]):
            rows.append(row)
            show(row)
    if run_maven:  # a real compile or test failure fails again; a repository race does not
        for i, row in enumerate(rows):
            if row.get("mvn_exit"):
                rows[i] = {**check(Path(projects[i]), run_maven, a.timeout), "retried": True}
                show(rows[i])

    ok = sum(r["released"] for r in rows)
    report = {"projects": len(rows), "released": ok, "maven": run_maven, "rows": rows}
    (root / "release_report.json").write_text(json.dumps(report, indent=2))
    with open(root / "release_report.csv", "w", newline="") as f:
        cols = ["project", "loc_main", "methods", "expected_tests", "tests_run", "tests_failed", "mvn_exit",
                "mvn_seconds", "released", "reasons"]
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({**r, "reasons": "; ".join(r["reasons"])})
    print(f"\n{ok}/{len(rows)} released. Report: {root / 'release_report.json'}")
    sys.exit(0 if ok == len(rows) else 1)


if __name__ == "__main__":
    main()
