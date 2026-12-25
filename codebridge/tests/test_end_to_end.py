import json

from codebridge.analysis.run import analyze
from codebridge.evaluation.score import score
from codebridge.generator.generate import generate
from codebridge.pipeline.graph import (Command, build_graph, job_config, job_result, list_jobs,
                                       pending_interrupt, sqlite_checkpointer)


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
    cfg = job_config()
    res = g.invoke({"project_dir": str(p), "staging_dir": str(tmp_path / "stage"), "output_dir": str(tmp_path / "out"),
                    "meta": gt["meta"], "run_maven": False, "events": []}, cfg)
    assert pending_interrupt(res)["gate"] == 1
    res = g.invoke(Command(resume={"approved": True, "reviewer": "test"}), cfg)
    assert pending_interrupt(res)["gate"] == 2
    assert res["tests"]["rules_after"] == res["tests"]["rules_before"]
    assert res["security"]["cves_after"] == []
    res = g.invoke(Command(resume={"approved": True, "reviewer": "test"}), cfg)
    assert res["published"]["zip"].endswith(".zip")


def test_paused_job_survives_a_restart(tmp_path):
    """FR-O2: a job waiting at a gate is still there when the process (graph and connection) is new."""
    p, gt = generate(4, tmp_path / "gen", size="small")
    db = tmp_path / "jobs.sqlite"
    g = build_graph(sqlite_checkpointer(db))
    cfg = job_config()
    res = g.invoke({"project_dir": str(p), "staging_dir": str(tmp_path / "stage"), "output_dir": str(tmp_path / "out"),
                    "meta": gt["meta"], "run_maven": False, "events": []}, cfg)
    assert pending_interrupt(res)["gate"] == 1
    g.checkpointer.conn.close()

    g2 = build_graph(sqlite_checkpointer(db))         # "restart"
    jobs = list_jobs(g2)
    assert [(j["thread_id"], j["status"]) for j in jobs] == [(cfg["configurable"]["thread_id"], "waiting at gate 1")]
    assert jobs[0]["project_dir"] == str(p)
    saved = job_result(g2, cfg)
    assert pending_interrupt(saved)["gate"] == 1 and saved["plan"] == res["plan"]
    res = g2.invoke(Command(resume={"approved": True, "reviewer": "test"}), cfg)
    assert pending_interrupt(res)["gate"] == 2
    assert list_jobs(g2)[0]["status"] == "waiting at gate 2"


def test_gate_decisions_are_timed_and_kept(tmp_path):
    """FR-O5: reviewer, decision, comment and time at each gate; a rejection and the re-review both stay."""
    p, gt = generate(6, tmp_path / "gen", size="small")
    g = build_graph()
    cfg = job_config()
    g.invoke({"project_dir": str(p), "staging_dir": str(tmp_path / "stage"), "output_dir": str(tmp_path / "out"),
              "meta": gt["meta"], "run_maven": False, "events": []}, cfg)
    g.invoke(Command(resume={"approved": False, "reviewer": "asha", "comment": "keep LegacyHelper.padLeft",
                             "seconds": 95.24}), cfg)
    g.invoke(Command(resume={"approved": True, "reviewer": "asha", "seconds": 30}), cfg)
    res = g.invoke(Command(resume={"approved": True, "reviewer": "ravi", "seconds": 240.0}), cfg)
    assert res["published"]
    rows = [(r["gate"], r["plan_revision"], r["approved"], r["reviewer"], r["seconds"]) for r in res["reviews"]]
    assert rows == [(1, 1, False, "asha", 95.2), (1, 2, True, "asha", 30.0), (2, 2, True, "ravi", 240.0)]
    assert res["reviews"][0]["comment"] == "keep LegacyHelper.padLeft"
    gate_events = [e["msg"] for e in res["events"] if e["agent"].startswith("Human Gate")]
    assert gate_events[0].startswith("REJECTED by asha after 1.6 min") and "after 4.0 min" in gate_events[-1]
    assert "after 30 s of review" in res["docs"]["markdown"]
