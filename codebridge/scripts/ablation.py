"""FR-E2 baselines (rules only, model only) and FR-E3 ablations, on held-out generated projects.

Each configuration runs the whole pipeline (Maven tests and the golden-master sandbox on) on the same
projects, both gates approved by the script (reviewer "experiment"; the gates stay in the graph):

    full         fine-tuned model + rule fallback, Risk agent, Security agent, test-feedback retries
    rules_only   no model (FR-E2 baseline, = FR-E3 "remove the model")
    model_only   model drafts kept as they are: no rules for rejected drafts, no compile check (FR-E2)
    no_risk      Risk & Dead-Code agent removed: no dead code removed, no risk ranking
    no_retries   tests run once, no retry loop
    no_security  Security agent removed: nothing scanned or reported to the reviewer at Gate 2

    python scripts/ablation.py --seeds 0,11,12,40,41 --sandbox local [--configs full,rules_only] [--out ...]

Projects are logistics (the domain held out from the model's training), regenerated from the seeds
with the size and difficulty listed in training/data/manifest.json. The model's unit outputs are cached
on disk (greedy decoding is deterministic, so a cached output is the one the model would give again);
the time column of a configuration that reuses the cache is therefore not a model timing.
Writes ablation.json and ablation.csv (one row per project and configuration).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codebridge.generator.generate import generate  # noqa: E402
from codebridge.pipeline import graph as G  # noqa: E402
from codebridge.transform import model_transformer as MT  # noqa: E402

CONFIGS = {"full": [], "rules_only": ["model"], "model_only": ["fallback"], "no_risk": ["risk"],
           "no_retries": ["retries"], "no_security": ["security"]}
ROOT = Path(__file__).resolve().parents[1]


class CachedModel(MT.UnitModel):
    """The installed model behind a disk cache of unit prompt -> output (or rejection)."""

    def __init__(self, path: Path):
        self.path = path
        self.cache = json.loads(path.read_text()) if path.exists() else {}
        self.real = None
        self.hits = self.misses = 0

    def translate(self, prompts):
        key = lambda p: hashlib.sha256(p.encode()).hexdigest()
        todo = [p for p in prompts if key(p) not in self.cache]
        if todo:
            self.real = self.real or MT.load_model()
            for p, o in zip(todo, self.real.translate(todo)):
                self.cache[key(p)] = {"rejected": o.reason} if isinstance(o, MT.Rejected) else {"text": o}
            self.path.write_text(json.dumps(self.cache))
        self.hits += len(prompts) - len(todo)
        self.misses += len(todo)
        return [MT.Rejected(v["rejected"]) if "rejected" in v else v["text"]
                for v in (self.cache[key(p)] for p in prompts)]

    def release(self):
        self.real = None
        MT.unload_model()


def held_out(seeds: list[int]) -> list[dict]:
    manifest = json.loads((ROOT / "training/data/manifest.json").read_text())
    rows = {p["seed"]: p for p in manifest["projects"] if p["domain"] == "logistics"}
    missing = [s for s in seeds if s not in rows]
    if missing:
        raise SystemExit(f"not held-out logistics seeds: {missing}")
    return [rows[s] for s in seeds]


def gt_dead_left(gt: dict, staging: Path) -> int:
    """Ground-truth dead methods whose name is still in the migrated class (by class file name)."""
    left = 0
    for d in gt["dead_code"]:
        if d["kind"] != "method":
            continue
        cls, name = d["symbol"].split(".", 1)
        for f in staging.rglob(f"{cls}*.java"):
            if f"{name}(" in f.read_text(encoding="utf-8"):
                left += 1
                break
    return left


def run_one(project: Path, gt: dict, work: Path, ablate: list[str], sandbox: str) -> dict:
    g = G.build_graph(G.sqlite_checkpointer(work / "checkpoints.sqlite"))
    cfg = G.job_config()
    t0 = time.perf_counter()
    res = g.invoke({"project_dir": str(project), "staging_dir": str(work / "stage"), "output_dir": str(work / "out"),
                    "meta": gt["meta"], "run_maven": True, "run_sandbox": sandbox, "ablate": ablate,
                    "events": []}, cfg)
    for _ in range(2):
        if G.pending_interrupt(res):
            res = g.invoke(G.Command(resume={"approved": True, "reviewer": "experiment", "seconds": None}), cfg)
    secs = round(time.perf_counter() - t0, 1)
    tr, t, sec, plan = res["transform"], res["tests"], res["security"], res["plan"]
    st = tr.get("model", {})
    gm = t.get("golden_master", {})
    stage = work / "stage"
    loc = sum(sum(1 for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip())
              for f in (stage / "src/main/java").rglob("*.java"))
    row = {"classes": len(plan["steps"]), "model_drafted": st.get("model_used", 0),
           "rule_fallbacks": st.get("fallback", 0),
           "compile_reverted": len(st.get("compile_check", {}).get("reverted", [])),
           "maven": t.get("maven"), "tests_run": t.get("tests_run", 0), "tests_failed": t.get("tests_failed", 0),
           "golden_master_rate": gm.get("rate"), "golden_master_cases": gm.get("preservation", {}).get("total"),
           "rules_preserved": t["rules_after"], "rules_total": t["rules_before"],
           "retries": res.get("retries", 0), "dead_methods_removed": len(plan["remove_dead_methods"]),
           "dead_classes_removed": len(plan["remove_dead_classes"]), "gt_dead_methods_left": gt_dead_left(gt, stage),
           "loc_migrated": loc, "cves_reported": len(sec["cves_after"]),
           "code_findings_reported": len(sec["code_findings_after"]), "published": "zip" in res.get("published", {}),
           "seconds": secs}
    g.checkpointer.conn.close()
    return row


def write_csv(rows: list, path: Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def rescan_security(work: Path, out: Path) -> None:
    """Recount cves_reported and code_findings_reported with the scans the Security agent runs on the
    migrated project (its staging folder is kept). For runs made before the Semgrep --no-git-ignore fix,
    when Semgrep scanned no file under the git-ignored workspace/ and reported nothing."""
    from codebridge.analysis.javaparse import ingest
    from codebridge.security.scanners import code_scan, dependency_scan
    results_path = out / "ablation.json"
    rows = json.loads(results_path.read_text())
    for r in rows:
        if "security" in CONFIGS[r["config"]]:
            continue   # the agent was removed: it reported nothing, by design
        stage = work / f"{r['project']}-{r['config']}" / "stage"
        pm = ingest(stage)
        deps, code = dependency_scan(stage, pm), code_scan(stage, pm)
        r["cves_reported"] = sum(len(d["cves"]) for d in deps["dependencies"])
        r["code_findings_reported"] = len(code["findings"])
        print(f"{r['project']} {r['config']}: {r['cves_reported']} CVEs, {r['code_findings_reported']} code findings "
              f"({code['source']})", flush=True)
    results_path.write_text(json.dumps(rows, indent=1))
    write_csv(rows, out / "ablation.csv")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--seeds", default="0,11,12,40,41")
    ap.add_argument("--configs", default=",".join(CONFIGS))
    ap.add_argument("--sandbox", default="local", choices=["local", "docker", "off"])
    ap.add_argument("--work", default="workspace/ablation")
    ap.add_argument("--out", default="workspace/results")
    ap.add_argument("--rescan-security", action="store_true",
                    help="recount the Security agent's findings on the saved migrated projects (runs nothing else)")
    a = ap.parse_args(argv)
    work, out = Path(a.work), Path(a.out)
    if a.rescan_security:
        return rescan_security(work, out)
    work.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    model = CachedModel(work / "unit_cache.json") if MT.model_installed() else None
    G.load_model = lambda: model
    G.unload_model = (lambda: model.release()) if model else (lambda: None)
    results_path = out / "ablation.json"
    rows = json.loads(results_path.read_text()) if results_path.exists() else []
    done = {(r["seed"], r["config"]) for r in rows}
    for p in held_out([int(x) for x in a.seeds.split(",")]):
        proj, gt = generate(p["seed"], work / "legacy", size=p["size"], difficulty=p["difficulty"])
        for name in a.configs.split(","):
            if (p["seed"], name) in done:
                continue
            print(f"[{proj.name}] {name} ...", flush=True)
            row = {"seed": p["seed"], "project": proj.name, "size": p["size"], "difficulty": p["difficulty"],
                   "config": name, **run_one(proj, gt, work / f"{proj.name}-{name}", CONFIGS[name], a.sandbox)}
            print("   ", json.dumps(row), flush=True)
            rows.append(row)
            results_path.write_text(json.dumps(rows, indent=1))
    write_csv(rows, out / "ablation.csv")
    if model:
        print(f"model cache: {model.hits} hits, {model.misses} misses")
    print(f"wrote {out / 'ablation.csv'}")


if __name__ == "__main__":
    main()
