"""Build the training set for our own model: (legacy class -> Spring Boot class) pairs.

Every pair is produced by the generator + the rule-based transformer and is
only kept if the migrated project compiles and passes its characterization
tests (run with --verify on a machine with JDK 17+ and Maven).

Split by DOMAIN, not at random, so the test set measures generalisation:
  train = banking + insurance (+ telecom), validation = healthcare, test = logistics (SRS FR-M1).
  The SRS does not place telecom; it is in train until the owner decides otherwise.

  python training/export_pairs.py --seeds 0-299 --out training/data
"""
import argparse
import json
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codebridge.analysis.run import analyze  # noqa: E402
from codebridge.generator.generate import DEFAULT_DIFFICULTY, DIFFICULTIES, generate  # noqa: E402
from codebridge.transform.rule_based import transform_project  # noqa: E402

SPLIT = {"banking": "train", "insurance": "train", "telecom": "train", "healthcare": "validation",
         "logistics": "test"}


def mutate(src: str, rng: random.Random) -> str:
    """Light, behaviour-preserving noise so the model does not memorise template layout."""
    if rng.random() < 0.3:
        src = re.sub(r"\n\s*\n", "\n", src)                 # drop blank lines
    if rng.random() < 0.3:
        src = src.replace("    ", "  ")                     # 2-space indentation
    if rng.random() < 0.2:
        src = re.sub(r"^(\s*)(public|private|protected) ", r"\1/* legacy */ \2 ", src, count=1, flags=re.M)
    return src


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", default="0-49")
    ap.add_argument("--out", default="training/data")
    ap.add_argument("--work", default="workspace/pairs")
    ap.add_argument("--verify", action="store_true", help="keep only projects whose migration passes mvn test")
    ap.add_argument("--difficulty", choices=list(DIFFICULTIES), default=DEFAULT_DIFFICULTY,
                    help="moderate/hard add predicate methods, nested ifs, AuditSink fields (T13), reflection")
    a = ap.parse_args()
    lo, hi = map(int, a.seeds.split("-"))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    files = {s: open(out / f"{s}.jsonl", "w") for s in ("train", "validation", "test")}
    counts = {"train": 0, "validation": 0, "test": 0, "skipped_projects": 0}
    for seed in range(lo, hi + 1):
        proj, gt = generate(seed, Path(a.work) / "legacy", difficulty=a.difficulty)
        an = analyze(proj, with_baselines=False)
        mod = Path(a.work) / "modern" / proj.name.replace("legacy", "modern")
        res = transform_project(proj, mod, an, gt["meta"])
        if a.verify and subprocess.run([shutil.which("mvn") or "mvn", "-q", "-B", "test"], cwd=mod).returncode != 0:
            counts["skipped_projects"] += 1
            continue
        split = SPLIT[gt["meta"]["domain"]]
        rng = random.Random(seed)
        for legacy_rel, modern_rel in res["file_map"].items():
            layer = legacy_rel.split("/")[-2]
            src = (proj / legacy_rel).read_text()
            tgt = (mod / modern_rel).read_text()
            for variant in (src, mutate(src, rng)):
                files[split].write(json.dumps({"layer": layer, "source": f"migrate {layer}: {variant}",
                                               "target": tgt, "seed": seed}) + "\n")
                counts[split] += 1
    for f in files.values():
        f.close()
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
