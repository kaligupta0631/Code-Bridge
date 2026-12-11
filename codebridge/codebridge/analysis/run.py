"""One call that runs every static analysis and returns JSON-ready results."""
from __future__ import annotations

from pathlib import Path

from .analyzers import (build_call_graph, business_rules, code_security, dead_code, dependency_cves,
                        naive_dead_code, risk_ranking, smells)
from .javaparse import ingest


def lizard_cc(pm) -> dict:
    """Independent cross-check of our complexity counter (lizard is a separate tool)."""
    try:
        import lizard
    except ImportError:
        return {}
    out = {}
    for c in pm.classes.values():
        fns = lizard.analyze_file(str(pm.root / c.file)).function_list
        for m in c.methods:
            hit = [f for f in fns if m.start <= f.start_line <= m.end]
            if hit:
                out[f"{m.file}:{m.start}"] = hit[0].cyclomatic_complexity
    return out


def analyze(project_dir: str | Path, with_baselines: bool = True) -> dict:
    pm = ingest(project_dir)
    g = build_call_graph(pm)
    sm = smells(pm)
    res = {
        "summary": {
            "classes": len(pm.classes),
            "methods": sum(len(c.methods) for c in pm.classes.values()),
            "loc": sum(sum(1 for ln in s.splitlines() if ln.strip()) for s in pm.sources.values()),
            "call_graph_nodes": g.number_of_nodes(), "call_graph_edges": g.number_of_edges(),
            "java_version": pm.pom.get("java_version"),
        },
        "classes": [{"name": c.name, "file": c.file, "package": c.package, "superclass": c.superclass,
                     "annotations": c.annotations, "fields": c.fields, "methods": [m.name for m in c.methods]}
                    for c in pm.classes.values()],
        "methods": [{"class": m.cls, "method": m.name, "file": m.file, "start_line": m.start, "end_line": m.end,
                     "cc": m.cc, "params": m.params, "loc": m.loc} for m in pm.all_methods()],
        "call_graph": [[u, v] for u, v in g.edges()],
        "dead_code": dead_code(pm, g),
        "smells": sm,
        "business_rules": business_rules(pm),
        "dependencies": dependency_cves(pm),
        "code_security": code_security(pm),
        "risk": risk_ranking(pm, g, sm),
    }
    if with_baselines:
        res["naive_dead"] = naive_dead_code(pm, g)
        res["lizard_cc"] = lizard_cc(pm)
    return res
