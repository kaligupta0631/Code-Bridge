"""FR-T2: what the planner does with reviewer comments (pipeline/feedback.py)."""
from langgraph.types import Command

from codebridge.analysis.analyzers import risk_parts
from codebridge.generator.generate import generate
from codebridge.pipeline.feedback import HOW_TO, read_comments
from codebridge.pipeline.graph import build_graph, job_config, pending_interrupt


def row(cls, max_cc, sum_cc, methods, fan_in, fan_out, smells):
    r = {"class": cls, "max_cc": max_cc, "sum_cc": sum_cc, "methods": methods, "fan_in": fan_in,
         "fan_out": fan_out, "smells": smells}
    r["risk"] = round(sum(p for _, p in risk_parts(r)), 2)
    return {**r, "level": "HIGH" if r["risk"] >= 12 else "LOW"}


RISK = {"dead_code": {"entry_points": ["OrderServlet.doGet"], "reached": 9,
                      "dead_classes": [{"class": "LegacyOrderExporter"}],
                      "dead_methods": [{"class": "LegacyHelper", "method": "padLeft"},
                                       {"class": "LegacyHelper", "method": "oldChecksum"}],
                      "dead_branches": [{"class": "OrderService", "method": "place"}]},
        "ranking": [row("DbUtil", 3, 4, 2, 24, 0, 0), row("LegacyHelper", 6, 30, 12, 9, 0, 2),
                    row("OrderService", 5, 5, 1, 1, 2, 0)]}
CLASSES = ["DbUtil", "LegacyHelper", "OrderService", "LegacyOrderExporter"]


def said(*comments, approved=False, revision=1):
    reviews = [{"gate": 1, "plan_revision": revision, "approved": approved, "comment": c} for c in comments]
    keep, answers = read_comments(reviews, RISK, CLASSES)
    return keep, [a for x in answers for a in x["answers"]]


def test_keep_names_what_the_plan_removes():
    assert said("keep LegacyHelper.padLeft")[0] == {"LegacyHelper.padLeft"}
    assert said("please keep padleft and LegacyOrderExporter")[0] == {"LegacyHelper.padLeft", "LegacyOrderExporter"}
    assert said("Keep LegacyHelper, OrderService.")[0] == {"LegacyHelper", "OrderService"}
    keep, answers = said("keep DbUtil")
    assert keep == set() and answers == ["DbUtil: the plan was not going to remove it"]
    keep, answers = said("keep the tests")
    assert keep == set() and answers[0].startswith('"the": no class or removed method has this name')


def test_a_question_about_a_class_gets_its_risk_explained():
    """The two rejections of the gate study (30 Dec 2026) that the planner used to ignore."""
    keep, (answer,) = said("Ddbutil risk is very high")
    assert keep == set()
    assert answer.startswith("DbUtil: risk 13.6, HIGH (medium from 6, high from 12), from 24 methods of other classes "
                             "call it (+12.0), highest method complexity 3 (+1.2), average complexity 2.0 (+0.4).")
    assert answer.endswith('("Ddbutil" was read as DbUtil)')
    (answer,) = said("why legacyHelper have high risk now")[1]
    assert answer.startswith("LegacyHelper: risk ") and "2 code smells (+4.0)" in answer


def test_other_comments_are_answered_too_but_approvals_are_not():
    assert said("I do not like this")[1] == [HOW_TO]
    assert said("all good", approved=True) == (set(), [])
    assert said("") == (set(), [])


def test_a_keep_stays_in_force_and_only_the_latest_plan_is_answered():
    reviews = [{"gate": 1, "plan_revision": 1, "approved": False, "comment": "keep padLeft"},
               {"gate": 1, "plan_revision": 2, "approved": False, "comment": "keep oldChecksum"}]
    keep, answers = read_comments(reviews, RISK, CLASSES)
    assert keep == {"LegacyHelper.padLeft", "LegacyHelper.oldChecksum"}
    assert [a["comment"] for a in answers] == ["keep oldChecksum"]


def test_the_next_gate_shows_the_answers(tmp_path):
    p, gt = generate(6, tmp_path / "gen", size="small")
    g, cfg = build_graph(), job_config()
    first = g.invoke({"project_dir": str(p), "staging_dir": str(tmp_path / "s"), "output_dir": str(tmp_path / "o"),
                      "meta": gt["meta"], "run_maven": False, "events": []}, cfg)
    assert pending_interrupt(first)["plan"]["feedback"] == []
    dead = first["plan"]["remove_dead_methods"][0]
    name = f"{dead['class']}.{dead['method']}"
    res = g.invoke(Command(resume={"approved": False, "reviewer": "a", "comment": "why is DbUtil so high"}), cfg)
    plan = pending_interrupt(res)["plan"]
    assert plan["feedback"][0]["answers"][0].startswith("DbUtil: risk ")
    assert plan["remove_dead_methods"] == first["plan"]["remove_dead_methods"]
    g.invoke(Command(resume={"approved": False, "reviewer": "a", "comment": f"keep {name}"}), cfg)
    res = g.invoke(Command(resume={"approved": False, "reviewer": "a", "comment": "still not sure"}), cfg)
    plan = pending_interrupt(res)["plan"]
    assert plan["revision"] == 4 and plan["kept_by_reviewer"] == [name] and plan["feedback"][0]["answers"] == [HOW_TO]
    assert name not in {f"{d['class']}.{d['method']}" for d in plan["remove_dead_methods"]}
