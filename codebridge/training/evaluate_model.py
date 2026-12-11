"""Evaluate the fine-tuned model on the held-out domain (CPU is fine, just slow).

Reports: parse rate (tree-sitter, no syntax errors), exact match with the
reference target, and mean CPU seconds per class.
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codebridge.analysis.javaparse import _PARSER  # noqa: E402
from codebridge.transform.model_transformer import CodeT5Transformer  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--model", default="models/codebridge-codet5p-220m")
ap.add_argument("--data", default="training/data/test.jsonl")
ap.add_argument("--limit", type=int, default=100)
a = ap.parse_args()
m = CodeT5Transformer(Path(a.model))
rows = [json.loads(l) for l in open(a.data)][: a.limit]
parsed = exact = 0
t0 = time.time()
for r in rows:
    src = r["source"].split(": ", 1)[1]
    out = m.try_transform(r["layer"], src)
    if out is not None:
        parsed += 1
        exact += out.strip() == r["target"].strip()
n = max(len(rows), 1)
print(json.dumps({"samples": len(rows), "parse_rate": parsed / n, "exact_match": exact / n,
                  "cpu_seconds_per_class": (time.time() - t0) / n}))
