"""Score analysis output against the generator's ground truth."""
from __future__ import annotations

from collections import defaultdict


def prf(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else 1.0
    r = tp / (tp + fn) if tp + fn else 1.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return {"precision": round(p, 3), "recall": round(r, 3), "f1": round(f, 3), "tp": tp, "fp": fp, "fn": fn}


def overlap(a, b):
    return a["file"] == b["file"] and a["start_line"] <= b["end_line"] and b["start_line"] <= a["end_line"]


def match_spans(pred, gold, same=lambda p, g: True):
    used, tp = set(), 0
    for p in pred:
        for i, g in enumerate(gold):
            if i not in used and same(p, g) and overlap(p, g):
                used.add(i)
                tp += 1
                break
    return prf(tp, len(pred) - tp, len(gold) - tp), [g for i, g in enumerate(gold) if i not in used]


def score(analysis: dict, gt: dict) -> dict:
    res = {}
    # complexity
    gold = {(m["file"], m["start_line"]): m for m in gt["methods"]}
    pred = {(m["file"], m["start_line"]): m for m in analysis["methods"]}
    errs, exact, missing = [], 0, 0
    for k, g in gold.items():
        p = pred.get(k)
        if p is None:
            missing += 1
            continue
        d = abs(p["cc"] - g["cyclomatic_complexity"])
        errs.append(d)
        exact += d == 0
    res["complexity"] = {"methods_in_ground_truth": len(gold), "matched": len(errs), "missing": missing,
                         "exact_match_rate": round(exact / max(len(errs), 1), 3),
                         "mae": round(sum(errs) / max(len(errs), 1), 3)}
    if "lizard_cc" in analysis:
        lz = analysis["lizard_cc"]
        agree = sum(1 for k, g in gold.items() if lz.get(f"{k[0]}:{k[1]}") == g["cyclomatic_complexity"])
        res["complexity"]["lizard_exact_match_rate"] = round(agree / max(len(gold), 1), 3)

    # dead methods (method level; dead classes count through their methods)
    gold_dead = {(m["file"], m["class"], m["method"]) for m in gt["methods"] if m["dead"]}
    pred_dead = {(m["file"], m["class"], m["method"]) for m in analysis["dead_code"]["dead_methods"]}
    tp = len(gold_dead & pred_dead)
    res["dead_methods"] = prf(tp, len(pred_dead) - tp, len(gold_dead) - tp)
    res["dead_methods"]["missed"] = sorted(f"{c}.{m}" for _, c, m in gold_dead - pred_dead)
    res["dead_methods"]["false_alarms"] = sorted(f"{c}.{m}" for _, c, m in pred_dead - gold_dead)
    if "naive_dead" in analysis:
        nd = {(m["file"], m["class"], m["method"]) for m in analysis["naive_dead"]}
        t2 = len(gold_dead & nd)
        res["dead_methods_naive_baseline"] = prf(t2, len(nd) - t2, len(gold_dead) - t2)
    gold_br = [d for d in gt["dead_code"] if d["kind"] == "branch"]
    res["dead_branches"], _ = match_spans(analysis["dead_code"]["dead_branches"], gold_br)

    # smells per type
    by_type = defaultdict(lambda: ([], []))
    for s in analysis["smells"]:
        by_type[s["type"]][0].append(s)
    for s in gt["smells"]:
        by_type[s["type"]][1].append(s)
    res["smells"] = {t: match_spans(p, g)[0] for t, (p, g) in sorted(by_type.items())}
    tps = sum(v["tp"] for v in res["smells"].values())
    fps = sum(v["fp"] for v in res["smells"].values())
    fns = sum(v["fn"] for v in res["smells"].values())
    res["smells_overall"] = prf(tps, fps, fns)

    # business rules
    r, missed = match_spans(analysis["business_rules"], gt["business_rules"])
    res["business_rules"] = r
    res["business_rules"]["missed"] = [m["id"] for m in missed]
    # recall per rule form (FR-G16: plain, nested ifs, condition split into a predicate method)
    missed_ids = {m["id"] for m in missed}
    by_form = defaultdict(lambda: [0, 0])
    for g in gt["business_rules"]:
        f = by_form[g.get("form", "plain")]
        f[0] += 1
        f[1] += g["id"] not in missed_ids
    res["business_rules"]["recall_by_form"] = {k: {"gold": n, "found": k2, "recall": round(k2 / n, 3)}
                                               for k, (n, k2) in sorted(by_form.items())}

    # CVEs
    gold_cve = {c["id"] for d in gt["dependencies"] for c in d["cves"]}
    pred_cve = {c["id"] for d in analysis["dependencies"] for c in d["cves"]}
    t = len(gold_cve & pred_cve)
    res["cves"] = prf(t, len(pred_cve) - t, len(gold_cve) - t)
    return res
