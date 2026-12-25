"""FR-E4 realism: how close generated projects are to real ones, per metric.

For each metric (lines of code per class, methods per class, cyclomatic complexity per method, fan-out
per class = distinct other project classes it calls
through a receiver whose type resolves, or creates with `new`; the call graph's conservative name-only
links are left out) the script pools the values of every generated
project and of every real project, and reports the two-sample Kolmogorov-Smirnov distance
D = max |F_generated(x) - F_real(x)| (0 = same distribution, 1 = disjoint), with the means and medians.

    python scripts/realism.py --seeds 0-59 --real workspace/real/daytrader7 [--out workspace/results]

The generated sample cycles size (small, medium, large) and difficulty (easy, moderate, hard) with the
seed, as the model's pair export does. Writes realism.json and realism.csv.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import statistics
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codebridge.analysis.analyzers import _resolve  # noqa: E402
from codebridge.analysis.javaparse import ingest  # noqa: E402
from codebridge.generator.generate import generate  # noqa: E402

SIZES = ("small", "medium", "large")
LEVELS = ("easy", "moderate", "hard")
METRICS = ("loc_per_class", "methods_per_class", "cc_per_method", "fan_out_per_class")


def metrics(project: Path) -> dict[str, list[float]]:
    pm = ingest(project)
    out = {m: [] for m in METRICS}
    for c in pm.classes.values():
        lines = pm.sources[c.file].splitlines()[c.start - 1:c.end]
        out["loc_per_class"].append(sum(1 for ln in lines if ln.strip()))
        out["methods_per_class"].append(len(c.methods))
        callees = set()
        for m in c.methods:
            out["cc_per_method"].append(m.cc)
            targets = [_resolve(pm, c, m, recv) for recv, _, _ in m.calls] + list(m.news)
            callees.update(t for t in targets if t in pm.classes and t != c.name)
        out["fan_out_per_class"].append(len(callees))
    return out


def ks(a: list[float], b: list[float]) -> float:
    """Two-sample Kolmogorov-Smirnov statistic."""
    a, b = sorted(a), sorted(b)
    d = 0.0
    for x in sorted(set(a) | set(b)):
        fa = bisect.bisect_right(a, x) / len(a)
        fb = bisect.bisect_right(b, x) / len(b)
        d = max(d, abs(fa - fb))
    return round(d, 4)


def seeds(spec: str) -> list[int]:
    lo, _, hi = spec.partition("-")
    return list(range(int(lo), int(hi or lo) + 1))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--seeds", default="0-59")
    ap.add_argument("--real", nargs="+", default=["workspace/real/daytrader7"])
    ap.add_argument("--out", default="workspace/results")
    a = ap.parse_args(argv)
    gen = {m: [] for m in METRICS}
    with tempfile.TemporaryDirectory() as tmp:
        for s in seeds(a.seeds):
            p, _ = generate(s, Path(tmp), None, SIZES[s % 3], LEVELS[(s // 3) % 3])
            for k, v in metrics(p).items():
                gen[k] += v
    real = {m: [] for m in METRICS}
    for r in a.real:
        for k, v in metrics(Path(r)).items():
            real[k] += v
    rows = []
    for m in METRICS:
        rows.append({"metric": m, "ks_distance": ks(gen[m], real[m]),
                     "generated_n": len(gen[m]), "generated_mean": round(statistics.mean(gen[m]), 2),
                     "generated_median": statistics.median(gen[m]),
                     "real_n": len(real[m]), "real_mean": round(statistics.mean(real[m]), 2),
                     "real_median": statistics.median(real[m])})
        print(f"{m:20s} KS={rows[-1]['ks_distance']:.3f}  generated mean {rows[-1]['generated_mean']:7.2f} "
              f"median {rows[-1]['generated_median']:6}  | real mean {rows[-1]['real_mean']:7.2f} "
              f"median {rows[-1]['real_median']:6}")
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "realism.json").write_text(json.dumps({"seeds": a.seeds, "real": a.real, "rows": rows,
                                                  "values": {"generated": gen, "real": real}}, indent=1))
    with open(out / "realism.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {out / 'realism.csv'}")


if __name__ == "__main__":
    main()
