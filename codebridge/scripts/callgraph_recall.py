"""FR-A11: how many of the calls the compiler sees does the analyzer's call graph have?

    python scripts/callgraph_recall.py <project with compiled classes> [--classes <folder>] [--source <project>]

The project must be compiled (target/classes). `--source` scores another version of the same code against
these classes, for example the original DayTrader against the classes of its migrated copy, for the methods
both have. Needs a JDK (javap). Writes workspace/results/callgraph-<name>.json.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codebridge.analysis.javaparse import ingest  # noqa: E402
from codebridge.evaluation.callgraph import graph_edges, javap, parse_javap, reference_edges, score  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("project")
    ap.add_argument("--classes")
    ap.add_argument("--source")
    ap.add_argument("--out", default="workspace/results")
    a = ap.parse_args()
    files = parse_javap(javap(Path(a.classes or Path(a.project) / "target/classes")))
    pm = ingest(a.source or a.project)
    ref, mine = reference_edges(files, pm), graph_edges(pm)
    if a.source:                                   # only calls between methods that both versions have
        own = {n for e in graph_edges(ingest(a.project))["calls"] | reference_edges(files, ingest(a.project)) for n in e}
        mine = {k: {e for e in v if e[0] in own and e[1] in own} for k, v in mine.items()}
    res = {"project": Path(a.source or a.project).name, "class_files": len(files), **score(ref, mine)}
    print(f"{res['project']}: {res['class_files']} class files, {res['reference_calls']} calls between project "
          f"methods\n  recall {res['recall']:.1%} ({res['found']} found), precision {res['precision']:.1%}")
    for (u, v), _ in Counter(map(tuple, res["missed"])).most_common(15):
        print(f"  missed: {u} -> {v}")
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"callgraph-{res['project']}.json").write_text(json.dumps(res, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
