"""The review screen in app.py, driven the way a gate-study reviewer uses it (FR-O3, FR-O5, FR-E7)."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

pytest.importorskip("streamlit.testing.v1")
import streamlit as st  # noqa: E402
from streamlit.testing.v1 import AppTest  # noqa: E402

import gate_study  # noqa: E402
from codebridge.generator.generate import generate  # noqa: E402
from codebridge.pipeline.graph import build_graph, job_config, job_result  # noqa: E402


def to_gate1(g, tid, tmp, seed, domain):
    proj, gt = generate(seed, tmp / "legacy", domain, "small", "easy")
    name = proj.name.replace("legacy", "modern")
    g.invoke({"project_dir": str(proj.resolve()), "staging_dir": str(tmp / "staging" / tid / name),
              "output_dir": str(tmp / "migrated" / tid / name), "meta": gt["meta"],
              "run_maven": False, "run_sandbox": "off", "events": []}, job_config(tid))
    return proj


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEBRIDGE_CHECKPOINTS", str(tmp_path / "checkpoints.sqlite"))
    monkeypatch.chdir(tmp_path)                     # app.py's workspace/ is relative
    g = build_graph()
    to_gate1(g, "study-02", tmp_path, 301, "healthcare")
    to_gate1(g, "study-01", tmp_path, 300, "banking")
    to_gate1(g, "0stray00-not-a-study-job", tmp_path, 300, "banking")
    st.cache_resource.clear()
    yield g, AppTest.from_file(str(ROOT / "app.py"), default_timeout=120).run()
    st.cache_resource.clear()


def reviews(g, tid):
    return job_result(g, job_config(tid)).get("reviews", [])


def field(at, label):
    return next(x for x in at.main.text_input if x.label.startswith(label))


def test_a_reviewer_can_only_decide_the_opened_study_job(app):
    g, at = app
    assert not at.exception
    # study jobs first, named by their id, so the label is readable in a narrow sidebar
    assert [o.split(" | ")[0] for o in at.selectbox(key="pick_job").options] == ["study-01", "study-02", "0stray00"]
    at.button(key="open_job").click().run()
    assert not at.exception
    assert "study-01" in at.info[0].value and "gate 1" in at.info[0].value
    # the button that starts a different job is folded away while a review is waiting
    folded = next(e for e in at.expander if e.label.startswith("Start another migration job"))
    assert [b.key for b in folded.button] == ["start_job"] and not folded.proto.expanded

    # no name: nothing is saved
    at.button(key="approve").click().run()
    assert at.error and "name" in at.error[0].value and reviews(g, "study-01") == []

    # a rejection re-plans; its name and comment do not leak into the next decision
    field(at, "Reviewer name").set_value("AB")
    field(at, "Comment").set_value("keep LegacyHelper.padLeft")
    at.button(key="reject").click().run()
    assert not at.exception
    assert "gate 1" in at.info[0].value
    assert field(at, "Reviewer name").value == "" and field(at, "Comment").value == ""

    field(at, "Reviewer name").set_value("AB")
    at.button(key="approve").click().run()
    assert "gate 2" in at.info[0].value
    field(at, "Reviewer name").set_value(" CD ")
    at.button(key="approve").click().run()
    assert not at.exception and "study-01" in at.success[0].value
    got = [(r["gate"], r["approved"], r["reviewer"], r["comment"]) for r in reviews(g, "study-01")]
    assert got == [(1, False, "AB", "keep LegacyHelper.padLeft"), (1, True, "AB", ""), (2, True, "CD", "")]
    assert all(r["seconds"] >= 0 for r in reviews(g, "study-01"))
    # the finished job moves below the ones still to review
    at.run()
    assert [o.split(" | ")[0] for o in at.selectbox(key="pick_job").options] == ["study-02", "study-01", "0stray00"]


def test_a_picked_project_does_not_replace_an_opened_job(app, tmp_path):
    g, at = app
    proj, _ = generate(7, tmp_path / "workspace" / "generated", "telecom", "small", "easy")
    at.run()
    at.selectbox(key="existing_project").select(str(Path("workspace") / "generated" / proj.name)).run()
    assert not at.info or "study-01" not in at.info[0].value
    at.button(key="open_job").click().run()
    at.run()                                        # any later click keeps the job open
    assert not at.exception and "study-01" in at.info[0].value


def test_decisions_outside_the_study_are_reported_but_not_counted(app, tmp_path, capsys):
    g, at = app
    at.selectbox(key="pick_job").select(next(o for o in at.selectbox(key="pick_job").options if "0stray00" in o)).run()
    at.button(key="open_job").click().run()
    field(at, "Reviewer name").set_value("AB")
    at.button(key="approve").click().run()
    assert gate_study.outside_reviews(g) == [("0stray00", "banking-legacy-300-small", 1)]
    with pytest.raises(SystemExit, match="no gate decisions"):
        gate_study.report(tmp_path / "out")
    assert "not counted: 1 decision(s)" in capsys.readouterr().out
