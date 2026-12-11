"""Generate N projects and report mean analysis scores (the dataset-level table for the report).

  python scripts/batch_eval.py --seeds 0-49 [--size medium] [--difficulty easy|moderate|hard]
                               [--ablate all|dispatch,reflection,...] [--pmd] [--scanners] [--json out.json]

--ablate switches off analyses added for the harder variants (all = the M1 analyzer).
--pmd adds the PMD/CPD smell baseline (FR-E2); it needs PMD on PATH or PMD_HOME.
--scanners scores OSV-Scanner against the CVE table (recall, extra advisories) and Semgrep's CWE-89
findings against the sql_concat ground truth. OSV-Scanner queries api.osv.dev.
"""
import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codebridge.analysis.analyzers import FEATURES, ablation  # noqa: E402
from codebridge.analysis.run import analyze  # noqa: E402
from codebridge.evaluation.score import match_spans, score  # noqa: E402
from codebridge.generator.generate import (DEFAULT_DIFFICULTY, DEFAULT_SIZE, DIFFICULTIES, SIZES,  # noqa: E402
                                           generate)

PRF_KEYS = ("dead_methods", "dead_methods_naive_baseline", "dead_branches", "smells_overall",
            "business_rules", "cves")


def score_scanners(project: Path, gt: dict) -> dict:
    """OSV-Scanner vs the CVE table, and Semgrep CWE-89 vs the sql_concat ground truth."""
    from codebridge.security.scanners import osv_scan, semgrep_scan
    out = {}
    osv = osv_scan(project)
    if osv is not None:
        gold = {c["id"] for d in gt["dependencies"] for c in d["cves"]}
        found = {i for vs in osv.values() for v in vs for i in [v["id"]] + v["aliases"]}
        out["osv_table_recall"] = round(len(gold & found) / len(gold), 3) if gold else 1.0
        out["osv_advisories"] = sum(len(vs) for vs in osv.values())
        out["osv_extra_advisories"] = sum(1 for vs in osv.values() for v in vs
                                          if not ({v["id"]} | set(v["aliases"])) & gold)
    sg = semgrep_scan(project)
    if sg is not None:
        r = match_spans([f for f in sg if f["check_id"].startswith("cwe-89")],
                        [s for s in gt["smells"] if s["type"] == "sql_concat"])[0]
        out.update({"semgrep_cwe89_precision": r["precision"], "semgrep_cwe89_recall": r["recall"],
                    "semgrep_cwe89_f1": r["f1"], "semgrep_findings": len(sg)})
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", default="0-19")
    ap.add_argument("--size", choices=list(SIZES), default=DEFAULT_SIZE)
    ap.add_argument("--difficulty", choices=list(DIFFICULTIES), default=DEFAULT_DIFFICULTY)
    ap.add_argument("--ablate", default="", help=f"comma list from {','.join(FEATURES)}, or 'all'")
    ap.add_argument("--pmd", action="store_true", help="also score the PMD/CPD smell baseline")
    ap.add_argument("--scanners", action="store_true", help="also score OSV-Scanner and Semgrep")
    ap.add_argument("--out", default="workspace/batch")
    ap.add_argument("--json", help="write per-project and mean scores here")
    a = ap.parse_args(argv)
    lo, hi = map(int, a.seeds.split("-"))
    off = FEATURES if a.ablate == "all" else tuple(x for x in a.ablate.split(",") if x)
    pmd = None
    if a.pmd:
        from codebridge.evaluation import pmd_baseline as pmd
        if not pmd.available():
            sys.exit("PMD not found: put pmd on PATH or set PMD_HOME")
    agg, loc, rows = defaultdict(list), [], []
    forms = defaultdict(lambda: [0, 0])
    for s in range(lo, hi + 1):
        p, gt = generate(s, a.out, size=a.size, difficulty=a.difficulty)
        with ablation(*off):
            sc = score(analyze(p), gt)
        loc.append(gt["meta"]["loc_main"])
        agg["complexity_exact"].append(sc["complexity"]["exact_match_rate"])
        for k in PRF_KEYS:
            for m in ("precision", "recall", "f1"):
                agg[f"{k}.{m}"].append(sc[k][m])
        for t, v in sc["smells"].items():
            agg[f"ours.{t}.f1"].append(v["f1"])
        for f, v in sc["business_rules"]["recall_by_form"].items():
            forms[f][0] += v["gold"]
            forms[f][1] += v["found"]
        row = {"seed": s, "project": p.name, "loc": gt["meta"]["loc_main"], "features": gt["meta"]["features"],
               **{k: sc[k]["f1"] for k in PRF_KEYS},
               "dead_missed": sc["dead_methods"]["missed"], "dead_false_alarms": sc["dead_methods"]["false_alarms"],
               "rules_missed": sc["business_rules"]["missed"]}
        if pmd is not None:
            ps = pmd.score_baseline(pmd.run(p), gt)
            for t, v in ps["by_type"].items():
                agg[f"pmd.{t}.f1"].append(v["f1"])
            for m in ("precision", "recall", "f1"):
                agg[f"pmd.overall.{m}"].append(ps["overall"][m])
                agg[f"pmd.cpd_all_files.{m}"].append(ps["copy_paste_cpd_all_files"][m])
            row["pmd"] = ps["overall"]["f1"]
        if a.scanners:
            sr = score_scanners(p, gt)
            for k, v in sr.items():
                agg[f"scan.{k}"].append(v)
            row["scanners"] = sr
        rows.append(row)
    print(f"projects={hi - lo + 1} size={a.size} difficulty={a.difficulty}" +
          (f" ablated={','.join(off)}" if off else "") + "  "
          f"LOC mean={statistics.mean(loc):.0f} min={min(loc)} max={max(loc)}")
    means = {k: round(statistics.mean(v), 3) for k, v in agg.items()}
    for k, v in agg.items():
        if k.endswith(".f1") or k == "complexity_exact" or k.startswith(("business_rules", "dead_methods.", "scan.")):
            print(f"  {k:38s} mean={statistics.mean(v):.3f}  min={min(v):.3f}")
    form_recall = {f: {"gold": n, "found": k, "recall": round(k / n, 3)} for f, (n, k) in sorted(forms.items())}
    print("  business rule recall by form: " +
          ", ".join(f"{f}={v['found']}/{v['gold']} ({v['recall']:.3f})" for f, v in form_recall.items()))
    if a.json:
        Path(a.json).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json).write_text(json.dumps({"params": vars(a), "loc": {"mean": statistics.mean(loc), "min": min(loc),
                                                                       "max": max(loc)},
                                            "means": means, "rule_recall_by_form": form_recall, "projects": rows},
                                           indent=2))
    return means


if __name__ == "__main__":
    main()
