"""Evaluate the fine-tuned model on the held-out domain, logistics (FR-M3). Runs on the laptop's CPU.

Units (from training/data/test.jsonl): exact match with the rules' unit, CodeBLEU, the share that
parse, the share rejected (too long or no end within the limit), and CPU seconds per unit.

Classes (whole held-out projects, regenerated from the seeds in manifest.json): every web, service
and DAO class goes through the pipeline's model path, then the project is compiled (model drafts that
do not compile go back to the rules) and tested. Reported: parse rate, compile rate, exact match
with the rules' class, fallback rate, CPU seconds per class, and whether `mvn test` passes.

Times are wall-clock seconds on the laptop's CPU (CODEBRIDGE_MODEL_THREADS, default 1 thread with model-int8.pt, else 4), the
measure the SRS budget uses (PR5: under 20 s per class on 4 cores).

  python training/evaluate_model.py --units 300 --projects 3 [--resume]
  python training/evaluate_model.py --model ~/tools/codebridge-qwen05b --out workspace/eval/model-eval-qwen --resume
      # the second model (FR-M4): a folder with a .gguf file is run with llama.cpp (gguf_model.py)
"""
from __future__ import annotations

import argparse
import csv
import gc
import json
import random
import shutil
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from codebridge.analysis.javaparse import _PARSER  # noqa: E402
from codebridge.analysis.run import analyze  # noqa: E402
from codebridge.generator.generate import generate  # noqa: E402
from codebridge.transform.members import canonical  # noqa: E402
from codebridge.transform.model_transformer import (DEFAULT_DIR, MAX_NEW, CodeT5Transformer, Rejected,  # noqa: E402
                                                    compile_check)
from codebridge.transform.rule_based import transform_project  # noqa: E402
from training.gguf_model import MAX_NEW as LLAMA_MAX_NEW, GgufTransformer, find_gguf  # noqa: E402


def parses(kind: str, text: str) -> bool:
    code = text if kind == "header" else "class Probe {\n" + text + "\n}\n"
    return not _PARSER.parse(code.encode()).root_node.has_error


def eval_units(model, rows: list[dict], log: Path, resume: bool = False) -> tuple[dict, list[dict]]:
    """Each scored unit is appended to `log` (units.jsonl) at once; with resume, units already in it are
    kept, so a run stopped by sleep or a closed lid goes on where it stopped."""
    done = {}
    if resume and log.exists():
        for line in log.read_text(encoding="utf8").splitlines():
            if line.strip():
                rec = json.loads(line)
                done[rec["id"]] = rec
    keep = [done[r["id"]] for r in rows if r["id"] in done]
    with open(log, "w", encoding="utf8") as f:
        f.writelines(json.dumps(rec) + "\n" for rec in keep)
    if keep:
        print(f"resuming: {len(keep)} units already scored", flush=True)
    out = []
    sink = open(log, "a", encoding="utf8")
    for r in rows:
        if r["id"] in done:
            out.append(done[r["id"]])
            continue
        t = time.perf_counter()
        got = model.translate([r["source"]])[0]
        sec = time.perf_counter() - t
        rej = got.reason if isinstance(got, Rejected) else ""
        text = "" if rej else got
        out.append({"id": r["id"], "layer": r["layer"], "kind": r["kind"], "variant": r["variant"],
                    "source_tokens": r["source_tokens"], "rejected": rej, "parses": bool(text) and parses(r["kind"], text),
                    "exact": text.strip() == r["target"].strip(), "seconds": round(sec, 2),
                    "repaired": r["source"] in getattr(model, "repaired", ()),
                    "target": r["target"], "output": text})
        sink.write(json.dumps(out[-1]) + "\n")
        sink.flush()
        if len(out) % 25 == 0 or len(out) == len(rows):
            print(f"units {len(out)}/{len(rows)}: exact {sum(x['exact'] for x in out) / len(out):.1%}, "
                  f"mean {statistics.mean(x['seconds'] for x in out):.1f} s per unit", flush=True)
    sink.close()
    from codebleu import calc_codebleu
    cb = calc_codebleu([[x["target"]] for x in out], [x["output"] for x in out], lang="java")

    def rate(xs, key):
        return round(sum(bool(x[key]) for x in xs) / max(len(xs), 1), 4)

    by = defaultdict(list)
    for x in out:
        by[f"{x['layer']} {x['kind']}"].append(x)
    res = {"units": len(out), "exact_match": rate(out, "exact"), "parse_rate": rate(out, "parses"),
           "rejected": rate(out, "rejected"), "codebleu": round(cb["codebleu"], 4),
           "codebleu_parts": {k: round(v, 4) for k, v in cb.items() if k != "codebleu"},
           "seconds_per_unit": round(statistics.mean(x["seconds"] for x in out), 2) if out else 0,
           "seconds_per_unit_median": round(statistics.median(x["seconds"] for x in out), 2) if out else 0,
           "by_kind": {k: {"units": len(v), "exact_match": rate(v, "exact"), "parse_rate": rate(v, "parses")}
                       for k, v in sorted(by.items())},
           "noisy_variant_exact_match": rate([x for x in out if x["variant"] == 1], "exact")}
    return res, out


def draft_projects(model, projects: list[dict], work: Path) -> list[dict]:
    """Migrate each held-out project twice: rules only (the reference) and through the model path."""
    shutil.rmtree(work, ignore_errors=True)
    jobs = []
    for i, p in enumerate(projects):
        base = work / str(i)
        proj, gt = generate(p["seed"], base / "legacy", size=p["size"], difficulty=p["difficulty"])
        an = analyze(proj, with_baselines=False)
        rules_dir, out = base / "rules", base / "model"
        transform_project(proj, rules_dir, an, gt["meta"])
        t = time.perf_counter()
        res = transform_project(proj, out, an, gt["meta"], model=model)
        sec = time.perf_counter() - t
        st = res["model"]
        print(f"{proj.name}: {st['model_used']} of {st['model_used'] + st['fallback']} classes drafted "
              f"in {sec:.0f} s", flush=True)
        jobs.append({"p": p, "proj": proj, "rules": rules_dir, "out": out, "res": res, "seconds": sec})
    return jobs


def check_projects(jobs: list[dict], work: Path, mvn: str | None) -> dict:
    """Compile check (drafts that do not compile go back to the rules) and mvn test, after the model is
    released: the laptop has no room for the model and Maven at once."""
    rows = []
    for j in jobs:
        p, proj, res, out = j["p"], j["proj"], j["res"], j["out"]
        st = res["model"]
        asked = st["model_used"] + st["fallback"]
        parsed = st["model_used"]
        cc = compile_check(out, proj, res, mvn) if mvn and parsed else {"status": "skipped", "reverted": []}
        kept = {rel for rel in res["fallbacks"] if rel not in cc["reverted"]}
        exact = sum(1 for rel in kept if (j["rules"] / rel).exists()
                    and (out / rel).read_text() == canonical((j["rules"] / rel).read_text()))
        tests = None
        if mvn:
            tests = subprocess.run([mvn, "-q", "-B", "test"], cwd=out, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=1200).returncode == 0
        rows.append({"project": proj.name, "seed": p["seed"], "difficulty": p["difficulty"], "size": p["size"],
                     "classes": asked, "parsed": parsed, "compiled": len(kept) if mvn else None,
                     "exact": exact, "fallback": asked - (len(kept) if mvn else parsed),
                     "reasons": st["reasons"], "compile_check": cc["status"], "mvn_test_passed": tests,
                     "seconds": round(j["seconds"], 1), "units": st["units"]})
        print(json.dumps(rows[-1]), flush=True)
    shutil.rmtree(work, ignore_errors=True)
    n = sum(r["classes"] for r in rows) or 1
    return {"projects": rows, "classes": n,
            "parse_rate": round(sum(r["parsed"] for r in rows) / n, 4),
            "compile_rate": round(sum(r["compiled"] for r in rows) / n, 4) if mvn else None,
            "exact_match": round(sum(r["exact"] for r in rows) / n, 4),
            "fallback_rate": round(sum(r["fallback"] for r in rows) / n, 4),
            "seconds_per_class": round(sum(r["seconds"] for r in rows) / n, 2),
            "mvn_test_pass_rate": round(sum(bool(r["mvn_test_passed"]) for r in rows) / len(rows), 4)
            if mvn and rows else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=str(DEFAULT_DIR))
    ap.add_argument("--data", default="training/data")
    ap.add_argument("--units", type=int, default=300, help="test units to score (random sample, seed 0)")
    ap.add_argument("--projects", type=int, default=3, help="held-out projects to migrate as a whole")
    ap.add_argument("--out", default="workspace/eval/model-eval")
    ap.add_argument("--no-maven", action="store_true", help="skip the compile check and mvn test")
    ap.add_argument("--resume", action="store_true", help="keep the units already scored in <out>/units.jsonl")
    ap.add_argument("--work", default=str(ROOT / "workspace" / "eval" / "model-eval-work"),
                    help="scratch folder for the regenerated projects (deleted afterwards); outside OneDrive is faster")
    ap.add_argument("--max-new", type=int, default=MAX_NEW, help=argparse.SUPPRESS)   # smoke tests only
    a = ap.parse_args()
    data, out = Path(a.data), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    folder = Path(a.model).expanduser()
    if find_gguf(folder):
        model = GgufTransformer(folder, max_new=a.max_new if a.max_new != MAX_NEW else LLAMA_MAX_NEW)
    else:
        model = CodeT5Transformer(folder, max_new=a.max_new)
    load_s = round(time.time() - t0, 1)
    rows = [json.loads(line) for line in open(data / "test.jsonl", encoding="utf8")]
    random.Random(0).shuffle(rows)
    unit_res, unit_rows = eval_units(model, rows[:a.units], out / "units.jsonl", resume=a.resume)
    unit_res["decoder_repairs"] = dict(getattr(model, "repairs", {}))
    if hasattr(model, "repaired"):      # without the placeholder rule these units would be wrong
        unit_res["exact_match_plain_greedy"] = round(sum(x["exact"] and not x["repaired"] for x in unit_rows)
                                                     / max(len(unit_rows), 1), 4)
    with open(out / "units.csv", "w", newline="", encoding="utf8") as f:
        w = csv.DictWriter(f, fieldnames=[k for k in unit_rows[0] if k not in ("target", "output")] if unit_rows else [])
        w.writeheader()
        w.writerows({k: v for k, v in r.items() if k not in ("target", "output")} for r in unit_rows)
    manifest = json.loads((data / "manifest.json").read_text())
    held_out = [p for p in manifest["projects"] if p["domain"] == "logistics" and p.get("pairs")]
    picked = sorted(held_out, key=lambda p: (["easy", "moderate", "hard"].index(p["difficulty"]), p["seed"]))
    picked = [next(p for p in picked if p["difficulty"] == d) for d in ("easy", "moderate", "hard")
              if any(p["difficulty"] == d for p in picked)][:a.projects]
    mvn = None if a.no_maven else shutil.which("mvn")
    work = Path(a.work)
    before = dict(getattr(model, "repairs", {}))
    jobs = draft_projects(model, picked, work)
    project_repairs = {k: v - before.get(k, 0) for k, v in getattr(model, "repairs", {}).items()}
    memory = getattr(model, "peak_memory_mb", lambda: None)()
    getattr(model, "close", lambda: None)()
    del model
    gc.collect()
    proj_res = check_projects(jobs, work, mvn)
    proj_res["decoder_repairs"] = project_repairs
    run = json.loads((folder / "run.json").read_text()) if (folder / "run.json").exists() else {}
    result = {"model": a.model, "load_seconds": load_s, "peak_memory_mb": memory, "test_domain": "logistics", "units": unit_res,
              "classes": proj_res, "training": {k: run.get(k) for k in ("train_pairs", "epochs", "minutes", "gpu_name",
                                                                         "validation_exact_match_greedy", "final_eval")}}
    (out / "summary.json").write_text(json.dumps(result, indent=2))
    print(json.dumps({k: v for k, v in result.items() if k != "classes"} | {
        "classes": {k: v for k, v in proj_res.items() if k != "projects"}}, indent=2))


if __name__ == "__main__":
    main()
