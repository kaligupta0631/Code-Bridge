"""FR-E8: every experiment's results as CSV tables and PNG charts for the report.

    python scripts/report_figures.py [--results workspace/results] [--out workspace/results/report]

Reads whatever result files exist (a missing one skips its table and chart):
  results/batch-<difficulty>.json, batch-<difficulty>-m1.json   scripts/batch_eval.py --json (FR-E1, FR-E2)
  results/realism.json                                           scripts/realism.py (FR-E4)
  ../dataset*/manifest.json                                      scripts/make_dataset.py (FR-E5)
  results/real-<project>.json                                    scripts/real_eval.py (FR-E6)
  results/ablation.json                                          scripts/ablation.py (FR-E2, FR-E3)
  results/gate_study.json                                        scripts/gate_study.py report (FR-E7)
  ../eval/model-eval/summary.json                                training/evaluate_model.py (FR-M3)
Charts are drawn with Pillow (no plotting library needed): static, light, for print.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import statistics
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
SCALE = 2                                 # drawn at 2x for print
SURFACE, INK, INK2, GRID = "#ffffff", "#191919", "#666666", "#e3e3e3"
SERIES = ["#257de0", "#f47230", "#00b894"]   # validated categorical slots 1-3 (all-pairs safe)
LEVELS = ("easy", "moderate", "hard")


def nice_ticks(hi: float, n: int = 5) -> list[float]:
    """Round tick values from 0 covering hi, at most about n steps (1, 2, 2.5 or 5 times a power of ten)."""
    import math
    raw = (hi or 1) / n
    p = 10 ** math.floor(math.log10(raw))
    step = next(m * p for m in (1, 2, 2.5, 5, 10) if m * p >= raw)
    k = math.ceil(hi / step - 1e-9)
    return [round(i * step, 10) for i in range(k + 1)]


def tick_label(v: float) -> str:
    return f"{v:.0f}" if float(v).is_integer() else f"{v:g}"


def font(size: int, bold: bool = False):
    for name in (("seguisb.ttf", "arialbd.ttf") if bold else ("segoeui.ttf", "arial.ttf")):
        try:
            return ImageFont.truetype(f"C:/Windows/Fonts/{name}", size * SCALE)
        except OSError:
            continue
    try:
        return ImageFont.truetype("DejaVuSans.ttf", size * SCALE)
    except OSError:
        return ImageFont.load_default(size * SCALE)


class Canvas:
    def __init__(self, w: int, h: int, title: str, subtitle: str = ""):
        self.w, self.h = w * SCALE, h * SCALE
        self.img = Image.new("RGB", (self.w, self.h), SURFACE)
        self.d = ImageDraw.Draw(self.img)
        self.d.text((24 * SCALE, 16 * SCALE), title, fill=INK, font=font(17, True))
        if subtitle:
            self.d.text((24 * SCALE, 42 * SCALE), subtitle, fill=INK2, font=font(12))

    def text(self, xy, s, size=12, fill=INK2, anchor="la", bold=False):
        self.d.text((xy[0] * SCALE, xy[1] * SCALE), s, fill=fill, font=font(size, bold), anchor=anchor)

    def width(self, s, size=12):
        return self.d.textlength(s, font=font(size)) / SCALE

    def line(self, pts, fill=GRID, width=1, dash=None):
        pts = [(x * SCALE, y * SCALE) for x, y in pts]
        if not dash:
            self.d.line(pts, fill=fill, width=max(1, int(width * SCALE)), joint="curve")
            return
        (x0, y0), (x1, y1) = pts
        n = int(max(abs(x1 - x0), abs(y1 - y0)) // ((dash[0] + dash[1]) * SCALE)) + 1
        for i in range(n):
            t0 = i * (dash[0] + dash[1]) * SCALE
            t1 = t0 + dash[0] * SCALE
            L = max(abs(x1 - x0), abs(y1 - y0)) or 1
            a, b = min(t0 / L, 1), min(t1 / L, 1)
            self.d.line([(x0 + (x1 - x0) * a, y0 + (y1 - y0) * a), (x0 + (x1 - x0) * b, y0 + (y1 - y0) * b)],
                        fill=fill, width=max(1, int(width * SCALE)))

    def bar(self, x0, y0, x1, y1, fill, horizontal=False):
        """A bar with a 4px rounded data end, square at the baseline (y1 or x0 is the baseline)."""
        x0, y0, x1, y1 = (v * SCALE for v in (x0, y0, x1, y1))
        r = min(4 * SCALE, abs(x1 - x0) / 2, abs(y1 - y0) / 2)
        if abs(x1 - x0) < 1 or abs(y1 - y0) < 1:
            return
        self.d.rounded_rectangle([x0, y0, x1, y1], radius=r, fill=fill)
        if horizontal:
            self.d.rectangle([x0, y0, x0 + r, y1], fill=fill)
        else:
            self.d.rectangle([x0, y1 - r, x1, y1], fill=fill)

    def legend(self, names, x, y):
        for i, n in enumerate(names):
            self.d.rounded_rectangle([x * SCALE, (y + 3) * SCALE, (x + 10) * SCALE, (y + 13) * SCALE],
                                     radius=2 * SCALE, fill=SERIES[i])
            self.text((x + 15, y), n, size=12, fill=INK)
            x += 15 + self.width(n) + 22

    def save(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.img.save(path, dpi=(144 * SCALE // 2, 144 * SCALE // 2))
        print(f"  figure {path.name}")


def grouped_columns(path, title, subtitle, groups, series, values, fmt="{:.2f}", vmax=1.0, ylabel=""):
    """Vertical grouped columns: values[g][s] (None = no bar). One axis, baseline 0."""
    w, h = 760, 420
    c = Canvas(w, h, title, subtitle)
    left, right, top, bottom = 64, w - 24, 104, h - 56
    if len(series) > 1:
        c.legend(series, left, 70)
    for k in range(5):
        v = vmax * k / 4
        y = bottom - (bottom - top) * v / vmax
        c.line([(left, y), (right, y)])
        c.text((left - 8, y), fmt.format(v), size=11, anchor="rm")
    if ylabel:
        c.text((left - 52, top - 22), ylabel, size=11)
    band = (right - left) / len(groups)
    bw = min(24, (band * 0.7 - 2 * (len(series) - 1)) / len(series))
    for gi, g in enumerate(groups):
        cx = left + band * (gi + 0.5)
        total = len(series) * bw + 2 * (len(series) - 1)
        for si in range(len(series)):
            v = values[gi][si]
            x0 = cx - total / 2 + si * (bw + 2)
            if v is None:
                c.text((x0 + bw / 2, bottom - 14), "n/a", size=10, anchor="mm")
                continue
            y = bottom - (bottom - top) * min(v, vmax) / vmax
            c.bar(x0, y, x0 + bw, bottom, SERIES[si])
            c.text((x0 + bw / 2, y - 4), fmt.format(v), size=10, fill=INK, anchor="mb")
        c.text((cx, bottom + 10), g, size=12, fill=INK, anchor="ma")
    c.line([(left, bottom), (right, bottom)], fill=INK2)
    c.save(path)


def horizontal_bars(path, title, subtitle, labels, values, fmt="{:.2f}", vmax=None, ref=None):
    """One series of horizontal bars (labels on the left, the value at the bar's end)."""
    w = 760
    h = 110 + 34 * len(labels) + 40
    c = Canvas(w, h, title, subtitle)
    lw = max(c.width(s) for s in labels) + 16
    left, right, top = 24 + lw, w - 70, 84
    ticks = nice_ticks(vmax or max(values))
    vmax = ticks[-1]
    for t in ticks:
        x = left + (right - left) * t / vmax
        c.line([(x, top - 6), (x, top + 34 * len(labels))])
        c.text((x, top + 34 * len(labels) + 6), tick_label(t), size=11, anchor="ma")
    for i, (lab, v) in enumerate(zip(labels, values)):
        y = top + 34 * i + 5
        c.text((left - 10, y + 12), lab, size=12, fill=INK, anchor="rm")
        x1 = left + (right - left) * min(v, vmax) / vmax
        c.bar(left, y, x1, y + 22, SERIES[0], horizontal=True)
        c.text((x1 + 6, y + 12), fmt.format(v), size=11, fill=INK, anchor="lm")
    if ref is not None:
        x = left + (right - left) * ref[0] / vmax
        c.line([(x, top - 10), (x, top + 34 * len(labels))], fill=INK2, width=1.5, dash=(6, 4))
        c.text((x + 4, top - 22), ref[1], size=11)
    c.save(path)


def ecdf_panels(path, title, subtitle, panels):
    """Small multiples: each panel the ECDF of generated vs real values of one metric."""
    cols, pw, ph = 2, 380, 250
    rows = (len(panels) + 1) // 2
    w, h = cols * pw + 20, 100 + rows * ph
    c = Canvas(w, h, title, subtitle)
    c.legend(["Generated projects", "DayTrader 7"], 24, 66)
    for i, (name, gen, real, d) in enumerate(panels):
        ox, oy = 10 + (i % cols) * pw, 96 + (i // cols) * ph
        left, right, top, bottom = ox + 52, ox + pw - 20, oy + 30, oy + ph - 42
        c.text((left, oy + 6), f"{name}   (KS D = {d:.3f})", size=12, fill=INK, bold=True)
        p98 = sorted(gen + real)[int(0.98 * (len(gen) + len(real))) - 1] or 1     # clip the long tail at p98
        ticks = nice_ticks(p98, 4)
        hi = ticks[-1]
        for k in range(3):
            y = bottom - (bottom - top) * k / 2
            c.line([(left, y), (right, y)])
            c.text((left - 6, y), f"{k / 2:.1f}", size=10, anchor="rm")
        for t in ticks:
            c.text((left + (right - left) * t / hi, bottom + 6), tick_label(t), size=10, anchor="ma")
        c.text((right, bottom + 22), "values above the 98th percentile not shown", size=9, anchor="ra")
        for si, vals in enumerate((gen, real)):
            v = sorted(vals)
            pts, prev = [], 0.0
            for x in sorted(set(v)):
                if x > hi:
                    break
                f = bisect.bisect_right(v, x) / len(v)
                px = left + (right - left) * x / hi
                pts += [(px, bottom - (bottom - top) * prev), (px, bottom - (bottom - top) * f)]
                prev = f
            pts.append((right, pts[-1][1]) if pts else (right, bottom))
            if len(pts) > 1:
                c.line(pts, fill=SERIES[si], width=2)
        c.line([(left, bottom), (right, bottom)], fill=INK2)
    c.save(path)


def histogram(path, title, subtitle, values, bins, lo, hi, ref):
    w, h = 760, 380
    c = Canvas(w, h, title, subtitle)
    left, right, top, bottom = 64, w - 24, 104, h - 56
    counts = [0] * bins
    for v in values:
        counts[min(bins - 1, int((v - lo) / (hi - lo) * bins))] += 1
    cmax = max(counts) or 1
    for k in range(5):
        y = bottom - (bottom - top) * k / 4
        c.line([(left, y), (right, y)])
        c.text((left - 8, y), f"{cmax * k / 4:.0f}", size=11, anchor="rm")
    bw = (right - left) / bins
    for i, n in enumerate(counts):
        c.bar(left + i * bw + 1, bottom - (bottom - top) * n / cmax, left + (i + 1) * bw - 1, bottom, SERIES[0])
    for t in nice_ticks(hi - lo, 6):
        c.text((left + (right - left) * t / (hi - lo), bottom + 8), tick_label(round(lo + t, 10)), size=11, anchor="ma")
    x = left + (right - left) * (ref[0] - lo) / (hi - lo)
    c.line([(x, top - 18), (x, bottom)], fill=INK2, width=1.5, dash=(6, 4))
    c.text((x - 6, top - 30), ref[1], size=11, anchor="ra")
    c.line([(left, bottom), (right, bottom)], fill=INK2)
    c.save(path)


def write_csv(path: Path, rows: list[dict]):
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        w.writeheader()
        w.writerows(rows)
    print(f"  table  {path.name}")


def load(path: Path):
    return json.loads(path.read_text()) if path.exists() else None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--results", type=Path, default=ROOT / "workspace/results")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    res, out = a.results, a.out or a.results / "report"
    ws = res.parent

    # FR-E1/E2: analysis against ground truth, by difficulty; baselines and the M1 analyzer
    batch = {lv: load(res / f"batch-{lv}.json") for lv in LEVELS}
    m1 = {lv: load(res / f"batch-{lv}-m1.json") for lv in LEVELS}
    rows = []
    for lv in LEVELS:
        for name, b in (("CodeBridge", batch[lv]), ("M1 analyzer (FR-G16 analyses off)", m1[lv])):
            if b:
                rows.append({"difficulty": lv, "analyzer": name, "projects": len(b["projects"]), **b["means"]})
    write_csv(out / "analysis_scores.csv", rows)
    if any(batch.values()):
        grouped_columns(out / "fig_dead_code_f1.png", "Dead-method detection (F1) by difficulty",
                        "20 generated projects per level, scored against exact ground truth",
                        [lv for lv in LEVELS if batch[lv]],
                        ["CodeBridge", "M1 analyzer", "No-callers baseline"],
                        [[batch[lv]["means"]["dead_methods.f1"],
                          m1[lv]["means"]["dead_methods.f1"] if m1[lv] else None,
                          batch[lv]["means"]["dead_methods_naive_baseline.f1"]] for lv in LEVELS if batch[lv]])
        hard, hard1 = batch.get("hard"), m1.get("hard")
        if hard and hard1:
            forms = sorted(hard["rule_recall_by_form"])
            rr = lambda b, f: b["rule_recall_by_form"][f]["recall"] if isinstance(b["rule_recall_by_form"][f], dict) \
                else b["rule_recall_by_form"][f]
            grouped_columns(out / "fig_rule_recall_by_form.png", "Business-rule recall by rule form (hard)",
                            "Nested and split rules need the FR-G16 analyses", forms, ["CodeBridge", "M1 analyzer"],
                            [[rr(hard, f), rr(hard1, f)] for f in forms])

    # FR-E4 realism
    real = load(res / "realism.json")
    if real:
        write_csv(out / "realism.csv", real["rows"])
        names = {"loc_per_class": "Lines of code per class", "methods_per_class": "Methods per class",
                 "cc_per_method": "Cyclomatic complexity per method", "fan_out_per_class": "Fan-out per class"}
        ecdf_panels(out / "fig_realism_ecdf.png", "Generated projects vs a real application (FR-E4)",
                    f"Cumulative distributions; generated seeds {real['seeds']}, all sizes and difficulty levels",
                    [(names[r["metric"]], real["values"]["generated"][r["metric"]], real["values"]["real"][r["metric"]],
                      r["ks_distance"]) for r in real["rows"]])

    # FR-E5 diversity
    drows = []
    for mf in sorted(ws.glob("dataset*/manifest.json")):
        m = json.loads(mf.read_text())
        sims = [p["max_similarity"] for p in m["projects"][1:]]
        drows.append({"dataset": mf.parent.name, "generator": m["generator_version"],
                      "difficulty": m["params"].get("difficulty", "easy"), "projects": len(m["projects"]),
                      "rejected_as_too_similar": m["summary"]["rejected"],
                      "jaccard_mean": m["summary"].get("jaccard_mean"), "jaccard_max": m["summary"].get("jaccard_max"),
                      "threshold": m["params"]["similarity_threshold"], "loc_mean": m["summary"]["loc_mean"]})
        if mf.parent.name == "dataset-hard":
            histogram(out / "fig_diversity.png", "Each project's closest neighbour in the dataset (FR-E5)",
                      f"{len(m['projects'])} hard projects; 5-gram Jaccard to the most similar earlier project",
                      sims, 12, 0.0, 0.6, (m["params"]["similarity_threshold"], "rejection threshold 0.6"))
    write_csv(out / "diversity.csv", drows)

    # FR-E6 real code
    for rf in sorted(res.glob("real-*.json")):
        r = json.loads(rf.read_text())
        dc, cp, t = r["dead_code"], r.get("compile", {}), r.get("tests", {})
        cv = r.get("cves_migrated_resolved", {})
        write_csv(out / f"{rf.stem}.csv", [
            {"metric": "classes / methods", "value": f"{r['classes']} / {r['methods']}"},
            {"metric": "dead-code findings (Java EE analysis on)", "value": dc["findings"]},
            {"metric": "dead-code findings (M1 analyzer)", "value": dc["findings_without_jee"]},
            {"metric": "precision of findings (hand labels)", "value": dc.get("precision")},
            {"metric": "compile rate", "value": f"{cp.get('in_build')}/{cp.get('classes_migrated')} = {cp.get('compile_rate')}"},
            {"metric": "test pass rate", "value": f"{t.get('tests_run', 0) - t.get('tests_failed', 0)}/{t.get('tests_run')} "
                                                  f"= {t.get('pass_rate')} ({t.get('runtime', '')})"},
            {"metric": "CVEs, legacy declared dependencies", "value": r["cves_legacy_declared"]["cves"]},
            {"metric": "advisories, migrated resolved dependencies",
             "value": f"{cv.get('advisories')} in {cv.get('vulnerable')} of {cv.get('artifacts')} artifacts"
                      f" {cv.get('by_severity')}"}])
        horizontal_bars(out / f"fig_{rf.stem}_dead_code.png", f"Dead-code findings on {r['project']} (FR-E6)",
                        f"{dc.get('true_positives')} of {dc['findings']} findings confirmed dead by hand labelling",
                        ["Java EE analysis on", "Java EE analysis off (M1)"],
                        [dc["findings"], dc["findings_without_jee"]], fmt="{:.0f}")

    # FR-E2/E3 baselines and ablations
    ab = load(res / "ablation.json")
    if ab:
        write_csv(out / "ablation_runs.csv", ab)
        order = ["full", "rules_only", "model_only", "no_risk", "no_retries", "no_security"]
        summ = []
        for cfg in [c for c in order if any(r["config"] == c for r in ab)]:
            rs = [r for r in ab if r["config"] == cfg]
            gm = [r["golden_master_rate"] for r in rs if r["golden_master_rate"] is not None]
            summ.append({"config": cfg, "projects": len(rs),
                         "compiles_and_tests_pass": sum(r["maven"] == "passed" for r in rs),
                         "tests_failed": sum(r["tests_failed"] for r in rs),
                         "golden_master_mean": round(statistics.mean(gm), 4) if gm else None,
                         "golden_master_min": min(gm) if gm else None,
                         "rules_preserved": f"{sum(r['rules_preserved'] for r in rs)}/{sum(r['rules_total'] for r in rs)}",
                         "model_drafted": sum(r["model_drafted"] for r in rs),
                         "rule_fallbacks": sum(r["rule_fallbacks"] + r["compile_reverted"] for r in rs),
                         "retries": sum(r["retries"] for r in rs),
                         "gt_dead_methods_left": sum(r["gt_dead_methods_left"] for r in rs),
                         "loc_migrated": sum(r["loc_migrated"] for r in rs),
                         "cves_reported": sum(r["cves_reported"] for r in rs),
                         "code_findings_reported": sum(r["code_findings_reported"] for r in rs),
                         "minutes": round(sum(r["seconds"] for r in rs) / 60, 1)})
        write_csv(out / "ablation_summary.csv", summ)
        horizontal_bars(out / "fig_ablation_golden_master.png", "Behaviour preserved per configuration (FR-E2, FR-E3)",
                        "Golden-master rate: share of HTTP responses identical to the legacy app, mean over projects",
                        [s["config"] for s in summ], [s["golden_master_mean"] or 0 for s in summ], vmax=1.0)

    # FR-E7 gate study
    gs = load(res / "gate_study.json")
    if gs:
        write_csv(out / "gate_study_summary.csv", [
            {"reviews_by": k, "decisions": x["decisions"], "reviewers": x["reviewers"],
             "first_time_approval_rate": x["first_time_approval_rate"],
             **{f"approval_gate{gate}": v for gate, v in x["first_time_approval_by_gate"].items()},
             **{f"minutes_{m}": v for m, v in (x["minutes_per_review"] or {}).items() if m != "n"}}
            for k, x in {"everyone": gs, **gs["by_group"]}.items()])

    # FR-M3 model
    me = load(ws / "eval/model-eval/summary.json")
    if me:
        u, cl = me["units"], me["classes"]
        write_csv(out / "model_eval.csv", [
            {"level": "units", "n": u["units"], "exact_match": u["exact_match"], "parse_rate": u["parse_rate"],
             "codebleu": u["codebleu"], "seconds": u["seconds_per_unit"]},
            {"level": "classes", "n": cl["classes"], "exact_match": cl["exact_match"], "parse_rate": cl["parse_rate"],
             "compile_rate": cl["compile_rate"], "fallback_rate": cl["fallback_rate"], "seconds": cl["seconds_per_class"],
             "mvn_test_pass_rate": cl["mvn_test_pass_rate"]}])
    print(f"wrote {out}")


if __name__ == "__main__":
    sys.exit(main())
