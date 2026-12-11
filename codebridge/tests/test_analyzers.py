import pytest

from codebridge.analysis.analyzers import (CLONE_MIN_STATEMENTS, FEATURES, ablation, build_call_graph,
                                           business_rules, copy_paste_spans, dead_code, smells)
from codebridge.analysis.javaparse import ingest
from codebridge.analysis.run import analyze
from codebridge.evaluation.score import score
from codebridge.generator.generate import DIFFICULTIES, SIZES, generate


def _project(tmp_path, body: str):
    src = tmp_path / "src/main/java/com/acme/util"
    src.mkdir(parents=True)
    (src / "Sample.java").write_text("package com.acme.util;\n\npublic class Sample {\n" + body + "\n}\n")
    return ingest(tmp_path)


def _stmts(n, tag):
    return "\n".join(f'        System.out.println("{tag}{i}");' for i in range(n))


def test_copy_paste_finds_both_copies(tmp_path):
    k = CLONE_MIN_STATEMENTS
    pm = _project(tmp_path, f"    void a() {{\n        int x = 1;\n{_stmts(k + 1, 's')}\n    }}\n"
                            f"    void b() {{\n{_stmts(k + 1, 's')}\n        int y = 2;\n    }}")
    spans = copy_paste_spans(pm.classes["Sample"])
    assert len(spans) == 2 and all(e - s + 1 == k + 1 for s, e in spans)
    assert sum(s["type"] == "copy_paste" for s in smells(pm)) == 2


def test_copy_paste_ignores_short_runs(tmp_path):
    k = CLONE_MIN_STATEMENTS
    pm = _project(tmp_path, f"    void a() {{\n{_stmts(k - 1, 's')}\n        int x = 1;\n    }}\n"
                            f"    void b() {{\n{_stmts(k - 1, 's')}\n        int y = 2;\n    }}")
    assert copy_paste_spans(pm.classes["Sample"]) == []


def test_copy_paste_reports_outer_clone_once(tmp_path):
    inner = _stmts(CLONE_MIN_STATEMENTS, "n")
    block = "\n".join(f"        if (flag{i}) {{\n{inner}\n        }}" for i in range(CLONE_MIN_STATEMENTS))
    pm = _project(tmp_path, f"    boolean flag0, flag1, flag2, flag3, flag4;\n"
                            f"    void a() {{\n{block}\n    }}\n    void b() {{\n{block}\n    }}")
    spans = copy_paste_spans(pm.classes["Sample"])
    # the inner blocks repeat too, but they sit inside the two reported outer copies
    assert len(spans) == 2


@pytest.mark.parametrize("size", list(SIZES))
def test_analysis_matches_ground_truth_for_every_size(tmp_path, size):
    p, gt = generate(23, tmp_path, size=size)
    sc = score(analyze(p), gt)
    assert sc["complexity"]["exact_match_rate"] == 1.0
    assert sc["complexity"]["lizard_exact_match_rate"] == 1.0
    for key in ("dead_methods", "dead_branches", "smells_overall", "business_rules", "cves"):
        assert sc[key]["f1"] == 1.0, (key, sc[key])
    assert sc["smells"]["copy_paste"]["tp"] >= 2


@pytest.mark.parametrize("level", [d for d in DIFFICULTIES if d != "easy"])
def test_analysis_matches_ground_truth_for_harder_levels(tmp_path, level):
    p, gt = generate(23, tmp_path, size="small", difficulty=level)
    sc = score(analyze(p), gt)
    assert sc["complexity"]["exact_match_rate"] == 1.0 == sc["complexity"]["lizard_exact_match_rate"]
    for key in ("dead_methods", "dead_branches", "smells_overall", "business_rules", "cves"):
        assert sc[key]["f1"] == 1.0, (key, sc[key])
    assert set(sc["business_rules"]["recall_by_form"]) == {"plain", "nested", "split"}


def test_m1_analyzer_misses_the_harder_features(tmp_path):
    """With the FR-G16 analyses switched off, split rules and dispatch/reflection targets are missed."""
    p, gt = generate(23, tmp_path, size="small", difficulty="hard")
    with ablation(*FEATURES):
        sc = score(analyze(p), gt)
    assert sc["business_rules"]["recall_by_form"]["split"]["recall"] == 0.0
    assert sc["dead_methods"]["precision"] < 1.0       # live overrides / reflective targets reported dead
    assert sc["smells_overall"]["f1"] < 1.0            # nested ifs counted as two magic-number sites
    with pytest.raises(ValueError):
        with ablation("telepathy"):
            pass


def _multi(tmp_path, files: dict):
    for name, body in files.items():
        f = tmp_path / "src/main/java/com/acme/app" / f"{name}.java"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("package com.acme.app;\n\n" + body + "\n")
    return ingest(tmp_path)


SINKS = {
    "Sink": "public interface Sink {\n    void put(String s);\n}",
    "Used": "public class Used implements Sink {\n    public void put(String s) {\n        System.out.println(s);\n    }\n}",
    "Unused": "public class Unused implements Sink {\n    public void put(String s) {\n        System.err.println(s);\n    }\n}",
    "Main": "public class Main {\n    private Sink sink = new Used();\n    public static void main(String[] a) {\n"
            "        new Main().run();\n    }\n    void run() {\n        sink.put(\"x\");\n    }\n}",
}


def test_dispatch_reaches_only_instantiated_implementations(tmp_path):
    pm = _multi(tmp_path, SINKS)
    dc = dead_code(pm, build_call_graph(pm))
    dead = {f"{m['class']}.{m['method']}" for m in dc["dead_methods"]}
    assert "Used.put" not in dead and "Unused.put" in dead
    assert [c["class"] for c in dc["dead_classes"]] == ["Unused"]
    with ablation("dispatch"):
        dc = dead_code(pm, build_call_graph(pm))
    assert "Used.put" in {f"{m['class']}.{m['method']}" for m in dc["dead_methods"]}


REFLECT = {
    "Util": "import java.lang.reflect.Method;\n\npublic class Util {\n"
            "    public static Object call(Object target, String name, Object arg) {\n        try {\n"
            "            Method m = target.getClass().getMethod(name, arg.getClass());\n"
            "            return m.invoke(target, arg);\n        } catch (Exception e) {\n            return null;\n"
            "        }\n    }\n}",
    "Svc": "public class Svc {\n    public String hookA(String s) {\n        return s;\n    }\n"
           "    public String hookB(String s) {\n        return s;\n    }\n"
           "    public String other(String s) {\n        return s;\n    }\n"
           "    private String hidden(String s) {\n        return s;\n    }\n}",
    "Main": "public class Main {\n    private Svc svc = new Svc();\n    public static void main(String[] a) {\n"
            "        new Main().run(a[0]);\n    }\n    void run(String k) {\n"
            "        Util.call(svc, \"hookA\", \"x\");\n        Util.call(svc, \"hook\" + k, \"y\");\n    }\n}",
}


def test_reflective_wrapper_resolves_literal_and_prefixed_names(tmp_path):
    pm = _multi(tmp_path, REFLECT)
    g = build_call_graph(pm)
    assert {v for _, v, r in g.out_edges("Main.run", data="reflective") if r} == {"Svc.hookA", "Svc.hookB"}
    dead = {f"{m['class']}.{m['method']}" for m in dead_code(pm, g)["dead_methods"]}
    assert dead == {"Svc.other", "Svc.hidden"}


def test_nested_ifs_and_predicates_are_single_rules(tmp_path):
    pm = _project(tmp_path, """    private static final int LIMIT = 500;
    public String check(double amount, int level, String status) {
        if (amount > LIMIT) {
            if (level < 3) {
                return "REJECTED:LEVEL";
            }
        }
        if (isBlocked(status, amount)) {
            return "REJECTED:BLOCKED";
        }
        return "OK";
    }
    private boolean isBlocked(String s, double a) {
        return "BLOCKED".equals(s) && a > 10;
    }""")
    rules = business_rules(pm)
    assert len(rules) == 2
    nested, split = rules
    assert nested["nested"] and nested["condition_resolved"] == "amount > 500 && level < 3"
    assert nested["end_line"] - nested["start_line"] == 4
    assert split["via"] == ["isBlocked"] and split["condition"] == '("BLOCKED".equals(status) && amount > 10)'
    with ablation("nested_ifs", "predicates"):
        m1 = business_rules(pm)
    # M1: the nested block counts twice (outer and inner if) and the predicate rule is missed
    assert [(r["start_line"], r["end_line"]) for r in m1] == [(nested["start_line"], nested["end_line"]),
                                                             (nested["start_line"] + 1, nested["end_line"] - 1)]
