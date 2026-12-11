"""Build a dataset of N generated projects with a manifest (FR-G15) and a diversity filter (FR-G13).

  python scripts/make_dataset.py --count 50 --size medium [--difficulty hard] --out workspace/dataset

Slot i uses seed start+i. If the project's 5-gram Jaccard similarity to any project already in
the dataset exceeds the threshold (0.6), it is deleted and the slot is re-seeded with
start+i + k*RESEED_STRIDE (k = 1, 2, ...). The whole run is deterministic: the same arguments
and generator version give the same manifest checksums.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import shutil
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codebridge.generator.domains import DOMAINS  # noqa: E402
from codebridge.generator.generate import (DEFAULT_DIFFICULTY, DEFAULT_SIZE, DIFFICULTIES,  # noqa: E402
                                           GENERATOR_VERSION, SIZES, generate)
from codebridge.generator.similarity import NGRAM, SIMILARITY_THRESHOLD, jaccard, pairwise, shingles  # noqa: E402

RESEED_STRIDE = 1_000_003
MAX_ATTEMPTS = 10


def project_checksum(project: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(x for x in project.rglob("*") if x.is_file()):
        h.update(p.relative_to(project).as_posix().encode() + b"\0")
        h.update(p.read_bytes())
    return h.hexdigest()


def remove_tree(path: Path, attempts: int = 10) -> None:
    """shutil.rmtree that waits out short Windows file locks (OneDrive sync, virus scanners)."""
    for i in range(attempts):
        try:
            shutil.rmtree(path)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.5 * (i + 1))


def build(count: int, start: int, size: str, domain: str | None, out: Path, threshold: float,
          difficulty: str = DEFAULT_DIFFICULTY) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    accepted, sets, rejected = [], [], []
    for slot in range(count):
        base = start + slot
        for attempt in range(MAX_ATTEMPTS):
            seed = base + attempt * RESEED_STRIDE
            proj, gt = generate(seed, out, domain, size, difficulty)
            sh = shingles(proj)
            sims = [jaccard(sh, s) for s in sets]
            best = max(range(len(sims)), key=sims.__getitem__) if sims else None
            max_sim = sims[best] if sims else 0.0
            if max_sim <= threshold:
                break
            rejected.append({"slot": slot, "seed": seed, "similarity": round(max_sim, 4),
                             "too_similar_to": accepted[best]["dir"]})
            remove_tree(proj)
        else:
            raise SystemExit(f"slot {slot}: no seed under similarity {threshold} after {MAX_ATTEMPTS} attempts")
        m = gt["meta"]
        accepted.append({"slot": slot, "requested_seed": base, "seed": seed, "attempts": attempt + 1,
                         "dir": proj.name, "domain": m["domain"], "size": m["size"],
                         "difficulty": m["difficulty"], "features": m["features"], "loc_main": m["loc_main"],
                         "files": m["files"], "entities": len(m["entities"]),
                         "max_similarity": round(max_sim, 4),
                         "most_similar_to": accepted[best]["dir"] if best is not None else None,
                         "sha256": project_checksum(proj)})
        sets.append(sh)
        print(f"[{slot + 1}/{count}] {proj.name}  LOC={m['loc_main']}  max_jaccard={max_sim:.3f}"
              + (f"  (re-seeded {attempt}x)" if attempt else ""))
    pw = pairwise(sets)
    locs = [p["loc_main"] for p in accepted]
    return {
        "generator_version": GENERATOR_VERSION,
        "params": {"count": count, "start_seed": start, "size": size, "difficulty": difficulty,
                   "domain": domain or "random",
                   "ngram": NGRAM, "similarity_threshold": threshold, "reseed_stride": RESEED_STRIDE},
        "environment": {"python": platform.python_version(), "platform": platform.platform()},
        "summary": {"projects": len(accepted), "rejected": len(rejected),
                    "loc_mean": round(statistics.mean(locs)), "loc_min": min(locs), "loc_max": max(locs),
                    "domains": {d: sum(p["domain"] == d for p in accepted) for d in sorted(DOMAINS)},
                    "jaccard_mean": round(statistics.mean(pw), 4) if pw else 0.0,
                    "jaccard_max": round(max(pw), 4) if pw else 0.0},
        "projects": accepted,
        "rejected": rejected,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--count", type=int, default=50)
    ap.add_argument("--start-seed", type=int, default=0)
    ap.add_argument("--size", choices=list(SIZES), default=DEFAULT_SIZE)
    ap.add_argument("--difficulty", choices=list(DIFFICULTIES), default=DEFAULT_DIFFICULTY)
    ap.add_argument("--domain", choices=sorted(DOMAINS))
    ap.add_argument("--threshold", type=float, default=SIMILARITY_THRESHOLD)
    ap.add_argument("--out", default="workspace/dataset")
    a = ap.parse_args()
    out = Path(a.out)
    manifest = build(a.count, a.start_seed, a.size, a.domain, out, a.threshold, a.difficulty)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    s = manifest["summary"]
    print(f"\n{s['projects']} projects ({s['rejected']} re-seeded), LOC mean {s['loc_mean']} "
          f"[{s['loc_min']}, {s['loc_max']}], pairwise 5-gram Jaccard mean {s['jaccard_mean']} max {s['jaccard_max']}")
    print(f"manifest: {out / 'manifest.json'}")


if __name__ == "__main__":
    main()
