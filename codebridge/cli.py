"""CodeBridge command line.

  python cli.py generate --seed 42 [--domain banking]
  python cli.py analyze  workspace/generated/banking-legacy-42
  python cli.py migrate  workspace/generated/banking-legacy-42 [--maven] [--sandbox auto|docker|local]
  python cli.py jobs                      # saved jobs (SQLite checkpoints)
  python cli.py resume   <job id>         # continue a job, e.g. after a restart
  python cli.py sandbox  <legacy project> <migrated project> [--mode docker|local]
"""
import argparse
import json
import time
from pathlib import Path

from codebridge.analysis.run import analyze
from codebridge.evaluation.score import score
from codebridge.generator.domains import DOMAINS
from codebridge.generator.generate import DEFAULT_DIFFICULTY, DEFAULT_SIZE, DIFFICULTIES, SIZES, generate
from codebridge.pipeline.graph import (Command, build_graph, job_config, job_result, job_status, list_jobs,
                                       pending_interrupt)
from codebridge.sandbox.check import golden_check, summary as golden_summary
from codebridge.sandbox.runner import MODES

WS = Path("workspace")


def cmd_generate(a):
    p, gt = generate(a.seed, WS / "generated", a.domain, a.size, a.difficulty)
    m = gt["meta"]
    print(f"Generated {p}")
    print(f"  domain={m['domain']} size={m['size']} difficulty={m['difficulty']} LOC={m['loc_main']} entities={[e['name'] + ':' + e['web_style'] for e in m['entities']]}")
    print(f"  ground truth: {len(gt['methods'])} methods, {len(gt['dead_code'])} dead-code items, "
          f"{len(gt['business_rules'])} business rules, {len(gt['smells'])} smells, "
          f"{sum(len(d['cves']) for d in gt['dependencies'])} CVEs, {len(gt['characterization_tests'])} tests")


def cmd_analyze(a):
    res = analyze(a.project)
    gt_path = Path(a.project) / "ground_truth.json"
    out = Path(a.project) / "analysis.json"
    out.write_text(json.dumps(res, indent=2, default=str))
    print(f"Analysis written to {out}")
    if gt_path.exists():
        sc = score(res, json.loads(gt_path.read_text()))
        (Path(a.project) / "score.json").write_text(json.dumps(sc, indent=2))
        print(f"  complexity exact match {sc['complexity']['exact_match_rate']:.0%} (lizard agrees on "
              f"{sc['complexity'].get('lizard_exact_match_rate', 0):.0%})")
        for k in ("dead_methods", "dead_methods_naive_baseline", "dead_branches", "smells_overall",
                  "business_rules", "cves"):
            v = sc[k]
            print(f"  {k:30s} P={v['precision']:.2f} R={v['recall']:.2f} F1={v['f1']:.2f}")


def ask(payload, auto):
    print("\n" + "=" * 70 + f"\nHUMAN GATE {payload['gate']}: {payload['title']}\n" + "=" * 70)
    if payload["gate"] == 1:
        p = payload["plan"]
        for f in p.get("feedback", []):
            print(f"  Your comment at gate {f['gate']}: {f['comment']}")
            for a in f["answers"]:
                print(f"    -> {a}")
        for st in p["steps"]:
            print(f"  [{st['risk']:6s}] {st['layer']:8s} {st['class']:28s} -> {st['target']}")
        print(f"  remove {len(p['remove_dead_classes'])} dead classes, {len(p['remove_dead_methods'])} dead methods, "
              f"{len(p['remove_dead_branches'])} dead branches:")
        for d in p["remove_dead_methods"]:
            print(f"     - {d['class']}.{d['method']}  ({d['reason']})")
    else:
        sec, t = payload["security"], payload["tests"]
        print(f"  files changed: {len(payload['diffs'])}")
        print(f"  CVEs: {len(sec['cves_before'])} -> {len(sec['cves_after'])}; code findings after: "
              f"{len(sec['code_findings_after'])}  [{sec.get('scanner', 'offline')}]")
        print(f"  rules preserved {t['rules_after']}/{t['rules_before']}, maven: {t['maven']}")
        if payload.get("engine"):
            print(f"  engine: {payload['engine']}")
        if "golden_master" in t:
            print(f"  {golden_summary(t['golden_master'])}")
    if auto:
        print("  --auto-approve set (debug only): approving")
        return {"approved": True, "reviewer": "auto (debug)", "comment": "", "seconds": None}
    shown = time.monotonic()   # FR-O5: time from showing the gate to the decision
    who = input("Reviewer name: ").strip() or "reviewer"
    ok = input("Approve? [y/N]: ").strip().lower() == "y"
    comment = input("Comment (e.g. 'keep LegacyHelper.padLeft'): ").strip()
    return {"approved": ok, "reviewer": who, "comment": comment, "seconds": round(time.monotonic() - shown, 1)}


def cmd_migrate(a):
    proj = Path(a.project).resolve()
    meta = {}
    if (proj / "ground_truth.json").exists():
        meta = json.loads((proj / "ground_truth.json").read_text())["meta"]
    name = proj.name.replace("legacy", "modern")
    graph = build_graph()
    cfg = job_config()
    print(f"Job {cfg['configurable']['thread_id']} (saved after every step; continue later with "
          f"`python cli.py resume <job id>`)")
    state = {"project_dir": str(proj), "staging_dir": str(WS / "staging" / name),
             "output_dir": str(WS / "migrated" / name), "meta": meta, "run_maven": a.maven,
             "run_sandbox": a.sandbox, "events": []}
    drive(graph, cfg, graph.invoke(state, cfg), a.auto_approve)


def drive(graph, cfg, res, auto):
    """Answer gates until the job ends. Ctrl+C leaves the job saved at its gate."""
    try:
        while (payload := pending_interrupt(res)) is not None:
            res = graph.invoke(Command(resume=ask(payload, auto)), cfg)
    except (KeyboardInterrupt, EOFError):
        print(f"\nJob saved at its gate. Continue with: python cli.py resume {cfg['configurable']['thread_id']}")
        return
    print("\nAgent log:")
    for e in res["events"]:
        print(f"  {e['t']} [{e['agent']}] {e['msg']}")
    if res.get("published"):
        print(f"\nMigrated project: {res['published']['dir']}\nZip: {res['published']['zip']}")


def cmd_jobs(a):
    jobs = list_jobs(build_graph())
    if not jobs:
        print("No saved jobs.")
    for j in jobs:
        print(f"{j['thread_id']}  {j['updated'][:19]}  {j['status']:24s} {j['project']}")


def cmd_resume(a):
    graph = build_graph()
    cfg = job_config(a.job)
    res = job_result(graph, cfg)
    if not res:
        raise SystemExit(f"No saved job {a.job}. See `python cli.py jobs`.")
    st = job_status(graph, cfg)
    print(f"Resuming job {a.job} ({st['project']}): {st['status']}")
    if pending_interrupt(res) is None and st["next"]:
        res = graph.invoke(None, cfg)   # stopped mid-run: continue from the last saved step
    drive(graph, cfg, res, a.auto_approve)


def cmd_sandbox(a):
    res = golden_check(a.legacy, a.modern, a.mode, log=lambda m: print(f"  {m}"))
    print(golden_summary(res))
    for side in ("legacy_vs_expected", "preservation"):
        for x in res.get(side, {}).get("mismatches", [])[:10]:
            print(f"  {side} mismatch {x['id']} {x['endpoint']}: expected {x['expected']}, got {x['actual']}")
    for key in ("legacy_error", "legacy_log", "modern_log"):
        if res.get(key):
            print(f"--- {key}\n{res[key]}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(prog="codebridge")
    sp = ap.add_subparsers(dest="cmd", required=True)
    g = sp.add_parser("generate")
    g.add_argument("--seed", type=int, default=42)
    g.add_argument("--domain", choices=sorted(DOMAINS))
    g.add_argument("--size", choices=list(SIZES), default=DEFAULT_SIZE)
    g.add_argument("--difficulty", choices=list(DIFFICULTIES), default=DEFAULT_DIFFICULTY,
                   help="moderate/hard add reflection, interface dispatch, split and nested rules")
    an = sp.add_parser("analyze")
    an.add_argument("project")
    mg = sp.add_parser("migrate")
    mg.add_argument("project")
    mg.add_argument("--maven", action="store_true", help="compile and run tests in the sandbox (needs JDK 17+ and Maven)")
    mg.add_argument("--sandbox", choices=("off",) + MODES, default="off",
                    help="golden master: record the legacy app, replay on the migrated app (Docker or local JDK)")
    mg.add_argument("--auto-approve", action="store_true", help="debug only: skip the human gates")
    sp.add_parser("jobs", help="list saved migration jobs")
    rs = sp.add_parser("resume", help="continue a saved job")
    rs.add_argument("job")
    rs.add_argument("--auto-approve", action="store_true", help="debug only: skip the human gates")
    sb = sp.add_parser("sandbox", help="golden-master check between a legacy and a migrated project")
    sb.add_argument("legacy")
    sb.add_argument("modern")
    sb.add_argument("--mode", choices=MODES, default="auto")
    a = ap.parse_args()
    {"generate": cmd_generate, "analyze": cmd_analyze, "migrate": cmd_migrate, "jobs": cmd_jobs,
     "resume": cmd_resume, "sandbox": cmd_sandbox}[a.cmd](a)
