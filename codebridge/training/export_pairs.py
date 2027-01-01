"""Build the training set for our own model: member-level (legacy unit -> Spring Boot unit) pairs (FR-M1).

Each generated project is migrated by the rule-based transformer and, with --verify, kept only if the
migrated project passes `mvn test` (JDK 17+ and Maven needed). Every web, service and DAO class is cut
into units the way the pipeline cuts it (codebridge/transform/members.py): the class header and each
method that uses a legacy API, as the class looks after dead code is removed (what the model is given
in the pipeline). The target of each unit is the rules' output for it.

Noise (behaviour-preserving), one extra variant per class:
  - local variables and parameters renamed in the legacy class, then the rules are run again on it,
    so the target is still exact (names the rules rely on, such as request/response/out, are kept);
  - formatting of the source units: blank lines dropped, 2-space indentation, braces on their own
    line, a stray comment.

Split by domain, not at random, so the test set measures generalisation (SRS FR-M1; telecom placed in
train by the project owner): train = banking, insurance, telecom; validation = healthcare;
test = logistics. Difficulty and size cycle with the seed (easy/moderate/hard x small/medium/large)
unless fixed with --difficulty/--size. Exact duplicates are removed, and so are validation/test pairs
that also occur in train. Pairs longer than the model's limits are dropped and counted.

  python training/export_pairs.py --seeds 0-149 --verify --out training/data
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codebridge.analysis.javaparse import _PARSER  # noqa: E402
from codebridge.analysis.run import analyze  # noqa: E402
from codebridge.generator.generate import DIFFICULTIES, GENERATOR_VERSION, SIZES, generate  # noqa: E402
from codebridge.transform.members import MODEL_LAYERS, split_class, units  # noqa: E402
from codebridge.transform.model_transformer import MAX_NEW, MAX_SOURCE  # noqa: E402
from codebridge.transform.rule_based import _clean, apply_rules, transform_project  # noqa: E402

SPLIT = {"banking": "train", "insurance": "train", "telecom": "train", "healthcare": "validation",
         "logistics": "test"}
TOKENIZER = "Salesforce/codet5p-220m"
KEEP = {"request", "response", "out", "form", "mapping", "this", "super"}   # names the rules match on
SYNONYMS = {"conn": ["connection", "c", "dbConn"], "ps": ["stmt", "pst", "statement"],
            "rs": ["resultSet", "rows", "cursor"], "st": ["stmt2", "s"], "sql": ["query", "sqlText"],
            "e": ["ex", "err"], "ex": ["e2", "error"], "list": ["items", "found"], "sb": ["buf", "builder"],
            "id": ["key", "recId"], "rec": ["record", "item"], "count": ["n", "total"]}
SUFFIXES = ["Val", "2", "Tmp", "Local"]


# ----------------------------------------------------------------------------
# noise
# ----------------------------------------------------------------------------
def _nodes(n, types):
    if n.type in types:
        yield n
    for c in n.children:
        yield from _nodes(c, types)


def rename_locals(text: str, rng: random.Random) -> str:
    """Rename about half of the local variables and parameters of each method (identifiers only, never
    string contents or member names)."""
    data = text.encode()
    root = _PARSER.parse(data).root_node
    taken = set(re.findall(r"\w+", text))
    edits = []
    for m in _nodes(root, ("method_declaration",)):
        names = set()
        for d in _nodes(m, ("local_variable_declaration", "formal_parameter", "catch_formal_parameter",
                            "enhanced_for_statement", "resource")):
            for c in ([d] if d.type != "local_variable_declaration" else d.named_children):
                nm = c.child_by_field_name("name")
                if nm is not None and nm.type == "identifier":
                    names.add(nm.text.decode())
        new = {}
        for name in sorted(names - KEEP):
            if rng.random() < 0.5:
                options = SYNONYMS.get(name, [name + s for s in SUFFIXES])
                cand = [o for o in options if o not in taken and not o.endswith("Param")]
                if cand:
                    new[name] = rng.choice(cand)
                    taken.add(new[name])
        if not new:
            continue
        for ident in _nodes(m, ("identifier",)):
            p = ident.parent
            if p is not None and ((p.type == "method_invocation" and p.child_by_field_name("name") == ident) or
                                  (p.type == "field_access" and p.child_by_field_name("field") == ident) or
                                  p.type == "method_declaration"):
                continue
            name = ident.text.decode()
            if name in new:
                edits.append((ident.start_byte, ident.end_byte, new[name].encode()))
    for s, e, b in sorted(edits, reverse=True):
        data = data[:s] + b + data[e:]
    return data.decode()


def reformat(src: str, rng: random.Random) -> str:
    """Formatting-only noise for a source unit."""
    if rng.random() < 0.3:
        src = re.sub(r"\n\s*\n", "\n", src)
    if rng.random() < 0.3:
        src = re.sub(r"(?m)^((?:    )+)", lambda m: "  " * (len(m.group(1)) // 4), src)
    if rng.random() < 0.15:
        src = re.sub(r"(?m)^(\s*)(.*\S)\s*\{\s*$", lambda m: f"{m.group(1)}{m.group(2)}\n{m.group(1)}{{"
                     if not m.group(2).lstrip().startswith(("}", "//")) else m.group(0), src)
    if rng.random() < 0.15:
        src = re.sub(r"^(\s*)(public|private|protected) ", r"\1/* legacy */ \2 ", src, count=1, flags=re.M)
    return src


# ----------------------------------------------------------------------------
# pairs
# ----------------------------------------------------------------------------
def class_pairs(layer: str, src: str, tgt: str, path: str | None) -> list[dict] | None:
    """Unit pairs for one class: source = the unit as the pipeline sends it, target = the rules' unit."""
    u = units(layer, src, path)
    t = split_class(tgt)
    if u is None or t is None or len(u[0].methods) != len(t.methods):
        return None
    sp, us = u
    out = [{"kind": "header", "unit": sp.header, "prompt": us[0].prompt, "target": t.header}]
    out += [{"kind": "method", "unit": x.source, "prompt": x.prompt, "target": t.methods[x.index]} for x in us[1:]]
    return out


def project_pairs(mod: Path, res: dict, meta: dict, project_classes: set, rng: random.Random
                  ) -> tuple[list[dict], Counter]:
    pkg = meta["package"]
    styles = {e["name"]: e for e in meta["entities"]}
    rows, notes = [], Counter()
    for rel, text in res["inputs"].items():
        layer = rel.split(pkg.replace(".", "/") + "/", 1)[1].split("/")[0]
        if layer not in MODEL_LAYERS:
            continue
        cls = Path(rel).stem
        ent = re.sub(r"(Servlet|Action|Resource)$", "", cls)
        e = styles.get(ent, {"web_style": "servlet", "path": ent.lower()})
        path = e["path"] if layer == "web" and e["web_style"] != "jaxrs" else None
        variants = [(0, text, (mod / res["file_map"][rel]).read_text())]
        renamed = rename_locals(text, rng)
        if renamed != text and _PARSER.parse(renamed.encode()).root_node.has_error:
            notes["renamed variant does not parse"] += 1
            renamed = text
        if renamed != text:
            variants.append((1, renamed, _clean(apply_rules(layer, renamed, cls, pkg, e, project_classes, [])[1])))
        else:
            variants.append((1, text, variants[0][2]))
        for v, src, tgt in variants:
            pairs = class_pairs(layer, src, tgt, path)
            if pairs is None:
                notes["classes not aligned"] += 1
                continue
            for p in pairs:
                if v == 1:
                    noisy = reformat(p["unit"], rng)
                    p["prompt"] = p["prompt"][:len(p["prompt"]) - len(p["unit"])] + noisy
                rows.append({"layer": layer, "kind": p["kind"], "class": cls, "variant": v,
                             "source": p["prompt"], "target": p["target"]})
    return rows, notes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", default="0-149")
    ap.add_argument("--out", default="training/data")
    ap.add_argument("--work", default="workspace/pairs")
    ap.add_argument("--verify", action="store_true", help="keep only projects whose migration passes mvn test")
    ap.add_argument("--difficulty", choices=["mix", *DIFFICULTIES], default="mix")
    ap.add_argument("--size", choices=["mix", *SIZES], default="mix")
    a = ap.parse_args()
    from transformers import AutoTokenizer
    tok = AutoTokenizer.from_pretrained(TOKENIZER)
    lo, hi = map(int, a.seeds.split("-"))
    out, work = Path(a.out), Path(a.work)
    out.mkdir(parents=True, exist_ok=True)
    mvn = shutil.which("mvn") or "mvn"
    levels, sizes = list(DIFFICULTIES), list(SIZES)
    seen = {s: set() for s in SPLIT.values()}
    rows_by_split = {s: [] for s in seen}
    stats = Counter()
    projects = []
    t0 = time.time()
    for seed in range(lo, hi + 1):
        diff = levels[seed % 3] if a.difficulty == "mix" else a.difficulty
        size = sizes[(seed // 3) % 3] if a.size == "mix" else a.size
        shutil.rmtree(work, ignore_errors=True)
        proj, gt = generate(seed, work / "legacy", size=size, difficulty=diff)
        meta = gt["meta"]
        mod = work / "modern" / proj.name.replace("legacy", "modern")
        an = analyze(proj, with_baselines=False)
        res = transform_project(proj, mod, an, meta, post_rules=False)   # the units' targets (T25 and T26 run after them)
        info = {"seed": seed, "project": proj.name, "domain": meta["domain"], "difficulty": diff, "size": size}
        if a.verify:
            p = subprocess.run([mvn, "-q", "-B", "test"], cwd=mod, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
            info["verified"] = p.returncode == 0
            if not info["verified"]:
                projects.append(info)
                stats["projects failing mvn test"] += 1
                print(f"seed {seed}: migration failed mvn test, skipped", flush=True)
                continue
        split = SPLIT[meta["domain"]]
        rows, notes = project_pairs(mod, res, meta, {c["name"] for c in an["classes"]},
                                    random.Random(seed * 7919 + 11))
        stats.update(notes)
        kept = 0
        for r in rows:
            ns, nt = len(tok(r["source"]).input_ids), len(tok(r["target"]).input_ids)
            if ns > MAX_SOURCE or nt >= MAX_NEW:
                stats["pairs over the length limit"] += 1
                continue
            key = hashlib.sha1((r["source"] + "\0" + r["target"]).encode()).hexdigest()
            if key in seen[split]:
                stats["duplicate pairs"] += 1
                continue
            seen[split].add(key)
            r.update(info, split=split, source_tokens=ns, target_tokens=nt, key=key)
            rows_by_split[split].append(r)
            kept += 1
        info["pairs"] = kept
        projects.append(info)
        print(f"seed {seed}: {meta['domain']:10} {diff:8} {size:6} -> {split:10} {kept:4} pairs "
              f"({time.time() - t0:.0f}s)", flush=True)
    shutil.rmtree(work, ignore_errors=True)
    for s in ("validation", "test"):
        before = len(rows_by_split[s])
        rows_by_split[s] = [r for r in rows_by_split[s] if r["key"] not in seen["train"]]
        stats[f"{s} pairs also in train, removed"] += before - len(rows_by_split[s])
    counts = {}
    for s, rows in rows_by_split.items():
        with open(out / f"{s}.jsonl", "w", encoding="utf8") as f:
            for i, r in enumerate(rows):
                r.pop("key")
                f.write(json.dumps({"id": f"{s}-{i}", **r}) + "\n")
        counts[s] = {"pairs": len(rows), "projects": len({r["seed"] for r in rows}),
                     "by_kind": dict(Counter(f"{r['layer']} {r['kind']}" for r in rows)),
                     "by_difficulty": dict(Counter(r["difficulty"] for r in rows)),
                     "source_tokens_max": max((r["source_tokens"] for r in rows), default=0),
                     "target_tokens_max": max((r["target_tokens"] for r in rows), default=0)}
    manifest = {"generator_version": GENERATOR_VERSION, "seeds": a.seeds, "verified_with_mvn_test": a.verify,
                "split": SPLIT, "difficulty": a.difficulty, "size": a.size, "tokenizer": TOKENIZER,
                "max_source_tokens": MAX_SOURCE, "max_target_tokens": MAX_NEW - 1, "counts": counts,
                "notes": dict(stats), "projects": projects, "seconds": round(time.time() - t0)}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print(json.dumps({s: c["pairs"] for s, c in counts.items()} | {"notes": dict(stats)}))


if __name__ == "__main__":
    main()
