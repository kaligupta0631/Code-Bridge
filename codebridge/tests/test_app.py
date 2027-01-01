"""The review screen in app.py, driven the way a gate-study reviewer uses it (FR-O3, FR-O5, FR-E7)."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

pytest.importorskip("streamlit.testing.v1")
import streamlit as st  # noqa: E402
from streamlit.runtime import Runtime  # noqa: E402
from streamlit.testing.v1 import AppTest  # noqa: E402

import gate_study  # noqa: E402
from codebridge.generator.generate import generate  # noqa: E402
from codebridge.pipeline import graph as graph_module  # noqa: E402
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
    assert any("planner's answer" in i.value and "LegacyHelper.padLeft: kept" in i.value for i in at.info)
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


def button_keys(at):
    return [b.key for b in at.button]


def open_in_new_tab(tid):
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=120).run()
    at.selectbox(key="pick_job").select(next(o for o in at.selectbox(key="pick_job").options if o.startswith(tid))).run()
    at.button(key="open_job").click().run()
    assert not at.exception
    return at


def during_security_scan(monkeypatch, action):
    """Call action() while the agents work: inside the first security scan. Returns the list of scans made."""
    scans, real = [], graph_module.security_agent

    def scan(state):
        scans.append(state["project_dir"])
        if len(scans) == 1:
            runtime = Runtime._instance             # AppTest drops it after each run; the outer page still needs it
            try:
                action()
            finally:
                Runtime._instance = runtime
        return real(state)

    monkeypatch.setattr(graph_module, "security_agent", scan)
    st.cache_resource.clear()                       # the app builds its graph again, with this scan
    return scans


def test_a_running_job_is_not_started_again_from_another_tab(app, monkeypatch):
    """28 Dec 2026: study-08 was opened again while its agents worked; seven runs deleted each other's files."""
    g, _ = app
    seen = {}

    def other_tabs():
        seen["reopened"] = open_in_new_tab("study-01")          # the page refreshed, or another device
        stale = seen["stale"]                                   # a tab still showing gate 1
        field(stale, "Reviewer name").set_value("XY")
        seen["stale"] = stale.button(key="approve").click().run()

    scans = during_security_scan(monkeypatch, other_tabs)
    seen["stale"] = open_in_new_tab("study-01")
    first = open_in_new_tab("study-01")
    field(first, "Reviewer name").set_value("AB")
    first.button(key="approve").click().run()

    assert len(scans) == 1                                      # one run, whatever the other tabs did
    assert not first.exception and "gate 2" in first.info[0].value
    again = seen["reopened"]
    assert "Not started again" in again.warning[0].value and "working on **study-01**" in again.info[0].value
    assert "approve" not in button_keys(again) and again.button(key="start_job").disabled
    assert "running now" in list(again.sidebar.dataframe[0].value["status"])
    assert "decision was not saved" in seen["stale"].warning[0].value
    assert [(r["gate"], r["reviewer"]) for r in reviews(g, "study-01")] == [(1, "AB")]

    # when the agents have stopped, the other tab gets the review by itself
    again.run()
    assert not again.exception and "gate 2" in again.info[0].value
    assert not [w for w in again.warning if "started" in w.value or "stopped" in w.value]


def test_a_gate_decided_in_another_tab_is_not_decided_again(app):
    g, _ = app
    one, two = open_in_new_tab("study-01"), open_in_new_tab("study-01")
    for at, name in ((one, "AB"), (two, "XY")):
        field(at, "Reviewer name").set_value(name)
        at.button(key="reject").click().run()
        assert not at.exception
    assert "decision was not saved" in two.warning[0].value and "moved on" in two.warning[0].value
    assert [(r["plan_revision"], r["reviewer"]) for r in reviews(g, "study-01")] == [(1, "AB")]
    field(two, "Reviewer name").set_value("XY")                 # it now shows the new plan, open for review
    two.button(key="reject").click().run()
    assert [(r["plan_revision"], r["reviewer"]) for r in reviews(g, "study-01")] == [(1, "AB"), (2, "XY")]


def test_two_jobs_never_share_a_staging_folder_at_once(app, tmp_path, monkeypatch):
    """Jobs started in the app for one project write to the same folder."""
    proj, _ = generate(7, tmp_path / "workspace" / "generated", "telecom", "small", "easy")
    pick = str(Path("workspace") / "generated" / proj.name)

    def tab():
        at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=120).run()
        return at.selectbox(key="existing_project").select(pick).run()

    seen = {}

    def others():
        seen["new"] = tab().button(key="start_job").click().run()
        seen["waiting"] = seen["waiting"].button(key="approve").click().run()

    scans = during_security_scan(monkeypatch, others)
    first = tab().button(key="start_job").click().run()
    seen["waiting"] = tab().button(key="start_job").click().run()
    for at, name in ((first, "AB"), (seen["waiting"], "XY")):
        field(at, "Reviewer name").set_value(name)
    first.button(key="approve").click().run()
    assert len(scans) == 1 and "gate 2" in first.info[0].value
    for at, what in ((seen["new"], "Not started"), (seen["waiting"], "Your decision was not saved")):
        assert not at.exception and what in at.warning[0].value and "uses the same project" in at.warning[0].value


def test_a_run_that_fails_can_be_continued(app, monkeypatch):
    def fail():
        raise RuntimeError("scanner crashed")

    scans = during_security_scan(monkeypatch, fail)
    at = open_in_new_tab("study-01")
    field(at, "Reviewer name").set_value("AB")
    at.button(key="approve").click().run()
    assert at.exception and "scanner crashed" in at.exception[0].message
    at = open_in_new_tab("study-01")                            # not locked: continues from the last saved step
    assert len(scans) == 2 and "gate 2" in at.info[0].value


def test_the_study_reports_the_project_team_apart(tmp_path, monkeypatch):
    def r(gate, ok, who, seconds, comment=""):
        return {"gate": gate, "plan_revision": 1, "approved": ok, "reviewer": who, "seconds": seconds, "comment": comment}

    saved = {"study-01": [r(1, True, "ann", 60), r(2, True, "ann", 120)],
             "study-02": [r(1, True, "Owner", 6), r(2, True, "owner", 12)],
             "study-03": [r(1, False, "bob", 60, "keep X.y"), r(1, True, "bobb", 60), r(2, True, "owner", 30)],
             "study-04": []}
    monkeypatch.setattr(gate_study, "build_graph", lambda: None)
    monkeypatch.setattr(gate_study, "study_jobs", lambda g: [
        {"thread_id": t, "project": t, "status": "published" if v else "waiting at gate 1"} for t, v in saved.items()])
    monkeypatch.setattr(gate_study, "job_result", lambda g, cfg: {"reviews": saved[cfg["configurable"]["thread_id"]]})
    monkeypatch.setattr(gate_study, "warn_outside", lambda g: None)
    gate_study.main(["report", "--out", str(tmp_path), "--team", "OWNER", "--same", "bobb=bob"])
    s = json.loads((tmp_path / "gate_study.json").read_text())
    assert s["jobs"] == 4 and s["jobs_published_by"] == {"independent only": 1, "project team only": 1, "both": 1}
    own, team = s["by_group"]["independent"], s["by_group"]["project team"]
    assert (own["decisions"], own["reviewers"]) == (4, 2)                           # bob and bobb are one person
    assert (team["decisions"], team["reviewers"]) == (3, 1)                         # Owner and owner, too
    assert own["first_time_approval_rate"] == round(2 / 3, 4) and own["first_time_approval_by_gate"] == {"1": 0.5, "2": 1.0}
    assert own["minutes_per_review"] == {"mean": 1.25, "median": 1.0, "max": 2.0, "n": 4}
    assert s["first_time_approval_rate"] == round(5 / 6, 4) and s["comments"] == ["study-03 gate 1 (rejected): keep X.y"]
    assert "bobb" in (tmp_path / "gate_study.csv").read_text()                      # the name as typed is kept
    with pytest.raises(SystemExit, match="no decision by nobody"):
        gate_study.report(tmp_path, team=["nobody"])
