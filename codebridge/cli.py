"""CodeBridge command line.

  python cli.py generate --seed 42 [--domain banking]
  python cli.py analyze  workspace/generated/banking-legacy-42
  python cli.py migrate  workspace/generated/banking-legacy-42 [--maven]
"""
import argparse
import json
import sys
import uuid
from pathlib import Path

from codebridge.analysis.run import analyze
from codebridge.evaluation.score import score
from codebridge.generator.domains import DOMAINS
from codebridge.generator.generate import DEFAULT_DIFFICULTY, DEFAULT_SIZE, DIFFICULTIES, SIZES, generate
from codebridge.pipeline.graph import Command, build_graph, pending_interrupt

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
    if auto:
        print("  --auto-approve set (debug only): approving")
        return {"approved": True, "reviewer": "auto (debug)", "comment": ""}
    who = input("Reviewer name: ").strip() or "reviewer"
    ok = input("Approve? [y/N]: ").strip().lower() == "y"
    comment = input("Comment (e.g. 'keep LegacyHelper.padLeft'): ").strip()
    return {"approved": ok, "reviewer": who, "comment": comment}


def cmd_migrate(a):
    proj = Path(a.project).resolve()
    meta = {}
    if (proj / "ground_truth.json").exists():
        meta = json.loads((proj / "ground_truth.json").read_text())["meta"]
    name = proj.name.replace("legacy", "modern")
    graph = build_graph()
    cfg = {"configurable": {"thread_id": str(uuid.uuid4())}}
    state = {"project_dir": str(proj), "staging_dir": str(WS / "staging" / name),
             "output_dir": str(WS / "migrated" / name), "meta": meta, "run_maven": a.maven, "events": []}
    res = graph.invoke(state, cfg)
    while True:
        for e in res.get("events", [])[-12:]:
            pass
        payload = pending_interrupt(res)
        if payload is None:
            break
        res = graph.invoke(Command(resume=ask(payload, a.auto_approve)), cfg)
    print("\nAgent log:")
    for e in res["events"]:
        print(f"  {e['t']} [{e['agent']}] {e['msg']}")
    if res.get("published"):
        print(f"\nMigrated project: {res['published']['dir']}\nZip: {res['published']['zip']}")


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
    mg.add_argument("--auto-approve", action="store_true", help="debug only: skip the human gates")
    a = ap.parse_args()
    {"generate": cmd_generate, "analyze": cmd_analyze, "migrate": cmd_migrate}[a.cmd](a)
