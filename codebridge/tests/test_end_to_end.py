import json

from codebridge.analysis.run import analyze
from codebridge.evaluation.score import score
from codebridge.generator.generate import generate
from codebridge.pipeline.graph import Command, build_graph, pending_interrupt


def test_generator_is_deterministic(tmp_path):
    _, a = generate(5, tmp_path / "a")
    _, b = generate(5, tmp_path / "b")
    assert a == b


def test_analysis_matches_ground_truth(tmp_path):
    p, gt = generate(11, tmp_path)
    sc = score(analyze(p), gt)
    assert sc["complexity"]["exact_match_rate"] == 1.0
    assert sc["dead_methods"]["f1"] == 1.0
    assert sc["business_rules"]["recall"] == 1.0
    assert sc["dead_methods_naive_baseline"]["recall"] < 1.0


def test_pipeline_with_both_gates(tmp_path):
    p, gt = generate(3, tmp_path / "gen")
    g = build_graph()
    cfg = {"configurable": {"thread_id": "t1"}}
    res = g.invoke({"project_dir": str(p), "staging_dir": str(tmp_path / "stage"), "output_dir": str(tmp_path / "out"),
                    "meta": gt["meta"], "run_maven": False, "events": []}, cfg)
    assert pending_interrupt(res)["gate"] == 1
    res = g.invoke(Command(resume={"approved": True, "reviewer": "test"}), cfg)
    assert pending_interrupt(res)["gate"] == 2
    assert res["tests"]["rules_after"] == res["tests"]["rules_before"]
    assert res["security"]["cves_after"] == []
    res = g.invoke(Command(resume={"approved": True, "reviewer": "test"}), cfg)
    assert res["published"]["zip"].endswith(".zip")
