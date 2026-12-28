"""FR-E7 gate study: prepare migration jobs for real reviewers, then report their decisions.

    python scripts/gate_study.py prepare [--count 10] [--sandbox local]   # jobs study-01.. wait at Gate 1
    streamlit run app.py                                                   # reviewers: see docs/gate_study.md
    python scripts/gate_study.py status                                    # where each study job is
    python scripts/gate_study.py report [--out workspace/results]          # approval rate, minutes per review

`prepare` generates small projects (seeds 300.., domains and difficulties rotating; small keeps the
wait between the gates, while the agents migrate, test and replay the app, near 7 minutes; logistics
included, so some classes are drafted by the model when it is installed) and runs each job's agents up
to Gate 1 in the app's job store (workspace/checkpoints.sqlite). Nothing is approved by the script.

`report` reads every gate decision kept in the study jobs (`reviews`, FR-O5):
- first-time approval rate: share of (job, gate) pairs whose first decision was an approval;
- minutes per review: time from the gate being shown in the app to the decision (mean, median, max);
- per reviewer, and the reviewers' comments. Writes gate_study.csv (one row per decision) and gate_study.json.
`--team NAME ...` names reviewers who belong to the project team: their decisions are reported apart from the
independent ones, because a developer approving their own tool is weaker evidence. `--same typo=name` counts two
spellings as one person. The saved decisions are never changed.
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codebridge.generator.generate import generate  # noqa: E402
from codebridge.pipeline.graph import build_graph, job_config, job_result, list_jobs  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
WS = ROOT / "workspace"
PREFIX = "study-"
DOMAINS = ("banking", "healthcare", "insurance", "logistics", "telecom")
SIZES = ("small",)
LEVELS = ("easy", "moderate", "hard")


def prepare(count: int, sandbox: str, maven: bool) -> None:
    g = build_graph()
    existing = {j["thread_id"] for j in list_jobs(g)}
    for i in range(count):
        tid = f"{PREFIX}{i + 1:02d}"
        if tid in existing:
            print(f"{tid}: already prepared")
            continue
        seed = 300 + i
        proj, gt = generate(seed, WS / "study" / "legacy", DOMAINS[i % 5], SIZES[i % len(SIZES)], LEVELS[i % 3])
        name = proj.name.replace("legacy", "modern")
        res = g.invoke({"project_dir": str(proj.resolve()), "staging_dir": str((WS / "study" / "staging" / name).resolve()),
                        "output_dir": str((WS / "study" / "migrated" / name).resolve()), "meta": gt["meta"],
                        "run_maven": maven, "run_sandbox": sandbox, "events": []}, job_config(tid))
        plan = res["plan"]
        print(f"{tid}: {proj.name} waiting at Gate 1 (plan: {len(plan['steps'])} classes, remove "
              f"{len(plan['remove_dead_classes'])} classes + {len(plan['remove_dead_methods'])} methods)")


def study_jobs(g) -> list[dict]:
    return sorted((j for j in list_jobs(g) if j["thread_id"].startswith(PREFIX)), key=lambda j: j["thread_id"])


def outside_reviews(g) -> list[tuple[str, str, int]]:
    """Reviews of a study project made in another job (job, project, decisions): someone started a new job
    instead of reviewing the prepared one. They are not part of the study and are never counted."""
    projects = {j["project"] for j in study_jobs(g)}
    found = []
    for j in list_jobs(g):
        if j["project"] in projects and not j["thread_id"].startswith(PREFIX):
            n = len(job_result(g, job_config(j["thread_id"])).get("reviews", []))
            if n:
                found.append((j["thread_id"][:8], j["project"], n))
    return found


def warn_outside(g) -> None:
    for job, project, n in outside_reviews(g):
        print(f"not counted: {n} decision(s) on {project} in job {job}, which is not a study job")


def status() -> None:
    g = build_graph()
    for j in study_jobs(g):
        n = len(job_result(g, job_config(j["thread_id"])).get("reviews", []))
        print(f"{j['thread_id']}  {j['project']:36s} {j['status']:18s} {n} decision(s)")
    warn_outside(g)


def figures(rows: list[dict], first: list[dict]) -> dict:
    """Approval rate and review time of some decisions; `first` holds the first decision of each (job, gate)."""
    ids = {id(r) for r in rows}
    first = [r for r in first if id(r) in ids]
    rate = lambda rs: round(sum(r["approved"] for r in rs) / len(rs), 4) if rs else None  # noqa: E731
    timed = [r["seconds"] / 60 for r in rows if r.get("seconds") is not None]
    by_gate = {gate: [r for r in rows if r["gate"] == gate and r.get("seconds") is not None] for gate in (1, 2)}
    return {
        "decisions": len(rows), "reviewers": len({r["counted_as"] for r in rows}),
        "first_time_approval_rate": rate(first),
        "first_time_approval_by_gate": {gate: rate([r for r in first if r["gate"] == gate]) for gate in (1, 2)},
        "minutes_per_review": {"mean": round(statistics.mean(timed), 2), "median": round(statistics.median(timed), 2),
                               "max": round(max(timed), 2), "n": len(timed)} if timed else None,
        "minutes_per_review_by_gate": {gate: round(statistics.mean(r["seconds"] / 60 for r in x), 2)
                                       for gate, x in by_gate.items() if x},
    }


def report(out: Path, team=(), same=None) -> None:
    g = build_graph()
    same = {k.casefold(): v for k, v in (same or {}).items()}
    team = {n.casefold() for n in team}
    rows, names = [], {}                            # names: one spelling per person, whatever the capitals
    for j in study_jobs(g):
        for r in job_result(g, job_config(j["thread_id"])).get("reviews", []):
            who = same.get(r["reviewer"].casefold(), r["reviewer"])
            who = names.setdefault(who.casefold(), who)
            rows.append({"job": j["thread_id"], "project": j["project"], **r, "counted_as": who,
                         "group": "project team" if who.casefold() in team else "independent"})
    warn_outside(g)
    if not rows:
        raise SystemExit("no gate decisions in the study jobs yet")
    if unknown := team - {r["counted_as"].casefold() for r in rows}:
        raise SystemExit(f"--team: no decision by {', '.join(sorted(unknown))}")
    first = {}
    for r in rows:                                  # reviews are kept in decision order
        first.setdefault((r["job"], r["gate"]), r)
    first = list(first.values())
    by_reviewer = {}
    for r in rows:
        by_reviewer.setdefault(r["counted_as"], []).append(r)
    groups = {j["thread_id"]: {r["group"] for r in rows if r["job"] == j["thread_id"]}
              for j in study_jobs(g) if j["status"] == "published"}
    summary = {
        "jobs": len(study_jobs(g)), "jobs_published": len(groups),
        "jobs_published_by": {"independent only": sum(x == {"independent"} for x in groups.values()),
                              "project team only": sum(x == {"project team"} for x in groups.values()),
                              "both": sum(len(x) == 2 for x in groups.values())},
        **figures(rows, first),
        "by_group": {k: figures(v, first) for k in ("independent", "project team")
                     if (v := [r for r in rows if r["group"] == k])},
        "by_reviewer": {k: {"group": v[0]["group"], "decisions": len(v), "approved": sum(r["approved"] for r in v)}
                        for k, v in sorted(by_reviewer.items())},
        "comments": [f"{r['job']} gate {r['gate']} ({'approved' if r['approved'] else 'rejected'}): {r['comment']}"
                     for r in rows if r.get("comment")],
    }
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "gate_study.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        w.writeheader()
        w.writerows(rows)
    (out / "gate_study.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--count", type=int, default=10)
    p.add_argument("--sandbox", default="local", choices=["off", "auto", "docker", "local"])
    p.add_argument("--no-maven", action="store_true")
    sub.add_parser("status")
    r = sub.add_parser("report")
    r.add_argument("--out", type=Path, default=WS / "results")
    r.add_argument("--team", nargs="*", default=[], metavar="NAME", help="reviewers who belong to the project team")
    r.add_argument("--same", nargs="*", default=[], metavar="TYPO=NAME", help="two spellings of one reviewer")
    a = ap.parse_args(argv)
    if a.cmd == "prepare":
        prepare(a.count, a.sandbox, not a.no_maven)
    elif a.cmd == "status":
        status()
    else:
        report(a.out, a.team, dict(x.split("=", 1) for x in a.same))


if __name__ == "__main__":
    main()
