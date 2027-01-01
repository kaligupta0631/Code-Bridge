"""The model path (FR-M), with stand-in models: member-level units, drafts accepted or rejected, the
compile check, the pipeline report, and the training pair export. Only the decoder test needs torch."""
from __future__ import annotations

import importlib.util
import random
import re
import subprocess
from pathlib import Path

import pytest

from codebridge.analysis.javaparse import _PARSER
from codebridge.analysis.run import analyze
from codebridge.generator.generate import generate
from codebridge.pipeline import graph
from codebridge.transform import model_transformer as mt
from codebridge.transform.members import MODEL_LAYERS, LEGACY_API, canonical, class_name, split_class, units
from codebridge.transform.rule_based import transform_project

ROOT = Path(__file__).resolve().parents[1]


def _export_module():
    spec = importlib.util.spec_from_file_location("export_pairs", ROOT / "training" / "export_pairs.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("model")
    proj, gt = generate(2, tmp / "legacy", size="small", difficulty="hard")
    an = analyze(proj, with_baselines=False)
    rules = transform_project(proj, tmp / "rules", an, gt["meta"])
    # what the model is trained on: the rules without T25 and T26, which run on its drafts afterwards
    transform_project(proj, tmp / "targets", an, gt["meta"], post_rules=False)
    return {"proj": proj, "meta": gt["meta"], "an": an, "rules": rules, "rules_dir": tmp / "rules",
            "targets_dir": tmp / "targets", "tmp": tmp}


def _layer(rel, meta):
    return rel.split(meta["package"].replace(".", "/") + "/", 1)[1].split("/")[0]


class Oracle(mt.UnitModel):
    """Answers every unit with the rules' version of it (what a perfectly trained model would write)."""

    def __init__(self, project):
        self.answers = {}
        styles = {e["name"]: e for e in project["meta"]["entities"]}
        for rel, text in project["rules"]["inputs"].items():
            layer = _layer(rel, project["meta"])
            if layer not in MODEL_LAYERS:
                continue
            e = styles.get(Path(rel).stem.replace("Servlet", "").replace("Action", "").replace("Resource", ""), {})
            path = e.get("path") if layer == "web" and e.get("web_style") != "jaxrs" else None
            sp, us = units(layer, text, path)
            target = split_class((project["targets_dir"] / project["rules"]["file_map"][rel]).read_text())
            self.answers[us[0].prompt] = target.header
            for u in us[1:]:
                self.answers[u.prompt] = target.methods[u.index]

    def translate(self, prompts):
        return [self.answers.get(p, mt.Rejected("unknown unit")) for p in prompts]


def test_split_and_assemble_keep_every_token(project):
    for f in list(project["proj"].rglob("*.java")) + list(project["rules_dir"].rglob("*.java")):
        text = f.read_text()
        if split_class(text) is None:
            continue
        assert canonical(text).split() == text.split(), f
        assert canonical(canonical(text)) == canonical(text)


def test_units_are_the_header_and_the_legacy_api_methods(project):
    rel = next(r for r in project["rules"]["inputs"] if r.endswith("Dao.java"))
    sp, us = units("dao", project["rules"]["inputs"][rel])
    assert us[0].kind == "header" and us[0].prompt.startswith("migrate dao header jdbc: ")
    assert {u.index for u in us[1:]} == {i for i, m in enumerate(sp.methods) if LEGACY_API.search(m)}
    assert all(u.prompt == f"migrate dao method: {u.source}" for u in us[1:])


def test_perfect_drafts_are_used_and_match_the_rules(project, tmp_path):
    res = transform_project(project["proj"], tmp_path / "out", project["an"], project["meta"], model=Oracle(project))
    asked = sum(1 for r in res["inputs"] if _layer(r, project["meta"]) in MODEL_LAYERS)
    assert res["model"]["model_used"] == asked > 0 and res["model"]["fallback"] == 0
    assert res["file_map"] == project["rules"]["file_map"]
    for rel, new in res["file_map"].items():
        assert (tmp_path / "out" / new).read_text() == canonical((project["rules_dir"] / new).read_text()), new
    assert set(res["fallbacks"]) == {new for rel, new in res["file_map"].items()
                                     if _layer(rel, project["meta"]) in MODEL_LAYERS}


def test_bad_drafts_fall_back_to_the_rules(project, tmp_path):
    good = Oracle(project)

    class Flaky(mt.UnitModel):
        def translate(self, prompts):
            out = good.translate(prompts)
            if prompts[0].startswith("migrate dao header"):
                out[0] = "public class {"                     # broken header
            elif prompts[0].startswith("migrate web header"):
                out = [mt.Rejected("unit too long")] + out[1:]
            return out

    res = transform_project(project["proj"], tmp_path / "out", project["an"], project["meta"], model=Flaky())
    st = res["model"]
    n_dao = sum(1 for r in res["inputs"] if _layer(r, project["meta"]) == "dao")
    n_web = sum(1 for r in res["inputs"] if _layer(r, project["meta"]) == "web")
    assert st["reasons"] == {"header incomplete": n_dao, "unit too long": n_web}
    assert st["fallback"] == n_dao + n_web
    for rel, new in res["file_map"].items():
        if _layer(rel, project["meta"]) in ("dao", "web"):
            assert (tmp_path / "out" / new).read_bytes() == (project["rules_dir"] / new).read_bytes()
    assert any("model draft rejected (unit too long), rules used" in l for l in res["log"])


def test_compile_check_puts_the_rules_back_for_classes_that_do_not_compile(project, tmp_path, monkeypatch):
    out = tmp_path / "out"
    res = transform_project(project["proj"], out, project["an"], project["meta"], model=Oracle(project))
    bad = next(r for r in res["fallbacks"] if r.endswith("Controller.java"))
    (out / bad).write_text((out / bad).read_text().replace("@RestController", "@RestControler"))
    calls = []

    def fake_run(cmd, cwd=None, **kw):
        calls.append(cmd)
        if len(calls) == 1:
            err = f"[ERROR] {(out / bad).resolve()}:[12,2] cannot find symbol\n"
            return subprocess.CompletedProcess(cmd, 1, err, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    used = res["model"]["model_used"]
    cc = mt.compile_check(out, project["proj"], res, "mvn")
    assert cc == {"status": "passed", "rounds": 2, "reverted": [bad]}
    assert res["model"]["model_used"] == used - 1 and res["model"]["reasons"] == {"does not compile": 1}
    legacy = next(k for k, v in res["file_map"].items() if v == bad)
    assert (out / bad).read_text() == (project["rules_dir"] / bad).read_text()
    assert any(l.endswith("model draft did not compile, rules used") for l in res["log"])
    assert sum(1 for d in res["diffs"] if d["modern"] == bad) == 1 and legacy


def test_maven_error_paths_are_read_on_windows_and_linux(tmp_path):
    out = tmp_path / "proj"
    rel = "src/main/java/com/x/web/AController.java"
    win = f"[ERROR] /{out.resolve().as_posix()}/{rel}:[3,8] class X is public\n"
    nix = f"[ERROR] /work/{rel}:[3,8] error\n"
    spaced = f"[ERROR] /C:/Users/x/Code Bridge/proj/{rel}:[3,8] error\n"
    assert mt._error_files(out, win) == {rel}
    assert mt._error_files(out, nix) == {rel}
    assert mt._error_files(out, spaced) == {rel}


def test_proposals_follow_the_input_then_the_output_so_far():
    src = [9, 1, 2, 3, 7, 1, 2, 3, 8, 5]
    assert mt._propose(src, [0, 1, 2, 3], 2, 3, at=0) == ([7, 1], 4, True)      # first copy: from the start
    assert mt._propose(src, [0, 1, 2, 3], 2, 3, at=5) == ([8, 5], 8, True)      # then after the previous copy
    assert mt._propose(src, [0, 40, 41, 42, 6, 40, 41], 3, 3, at=2) == ([42, 6, 40], 2, False)   # own output
    assert mt._propose(src, [0, 44], 3, 3, at=2) == ([], 2, False)


def test_copy_decode_gives_the_same_tokens_as_greedy_generate():
    torch = pytest.importorskip("torch")
    transformers = pytest.importorskip("transformers")
    torch.manual_seed(0)
    cfg = transformers.T5Config(vocab_size=50, d_model=32, d_ff=64, d_kv=8, num_layers=2, num_heads=2,
                                decoder_start_token_id=0, pad_token_id=0, eos_token_id=1)
    model = transformers.T5ForConditionalGeneration(cfg).eval()
    rng = random.Random(3)
    for _ in range(5):
        src = [rng.randrange(2, 50) for _ in range(30)] + [1]
        with torch.no_grad():
            ref = model.generate(torch.tensor([src]), max_new_tokens=40, num_beams=1, do_sample=False)[0].tolist()[1:]
        ref = ref[:ref.index(1)] if 1 in ref else ref
        got = mt.copy_decode(model, src, 0, 1, 40, torch, k=6, n=2, partial=True)
        assert got == ref


def test_placeholder_runs_are_closed_and_filled_to_the_column_count():
    head = 'ps = conn.prepareStatement("INSERT INTO DRIVERS (LICENCE_NO, DRIVER_NAME, MAX_HOURS) VALUES ('
    assert not mt.placeholder_overrun(head + "?, ?, ?")
    assert mt.placeholder_overrun(head + "?, ?, ?, ?")
    assert not mt.placeholder_overrun(head + '?, ?, ?, ?)");')          # closed: the fill step handles it
    assert mt.close_placeholders(head + "?, ?, ?, ?, ") == head + "?, ?, ?)"
    source = 'migrate dao method: void create(Driver d) {\n    ' + head + '?, ?, ?)");\n    ps.setString(1, a);\n}'
    assert mt.close_placeholders(head + "?, ?, ?, ?, ", source) == head + '?, ?, ?)");'
    assert mt.close_placeholders("int x = 1;") is None
    short = head + '?, ?)");\n        ps.setString(1, a);'
    assert mt.fill_placeholders(short) == (head + '?, ?, ?)");\n        ps.setString(1, a);', 1)
    right = head + '?, ?, ?)");'
    assert mt.fill_placeholders(right) == (right, 0)
    built = '"INSERT INTO T (A, B) VALUES (\'" + a + "\', " + b + ")"'       # string-built SQL: left alone
    assert mt.fill_placeholders(built) == (built, 0) and not mt.placeholder_overrun(built)


def test_forced_prefix_continues_like_greedy_generate():
    torch = pytest.importorskip("torch")
    transformers = pytest.importorskip("transformers")
    torch.manual_seed(1)
    cfg = transformers.T5Config(vocab_size=50, d_model=32, d_ff=64, d_kv=8, num_layers=2, num_heads=2,
                                decoder_start_token_id=0, pad_token_id=0, eos_token_id=1)
    model = transformers.T5ForConditionalGeneration(cfg).eval()
    rng = random.Random(4)
    for _ in range(4):
        src = [rng.randrange(2, 50) for _ in range(30)] + [1]
        prefix = [rng.randrange(2, 50) for _ in range(5)]
        with torch.no_grad():
            ref = model.generate(torch.tensor([src]), decoder_input_ids=torch.tensor([[0, *prefix]]),
                                 max_new_tokens=30, num_beams=1, do_sample=False)[0].tolist()[1:]
        ref = ref[:ref.index(1)] if 1 in ref else ref
        got, status = mt.decode(model, src, 0, 1, 35, torch, k=6, n=2, prefix=prefix)
        assert got == ref
        stopped, why = mt.decode(model, src, 0, 1, 35, torch, k=6, n=2, prefix=prefix,
                                 stop=lambda toks, new: len(toks) >= 8)
        assert why == "stopped" and stopped[:len(prefix)] == prefix and len(stopped) >= 8


def test_pipeline_reports_the_model_and_retries_with_rules_only(tmp_path, monkeypatch):
    class Echo(mt.UnitModel):
        """Writes every unit back unchanged: parses, so it is used (no Maven here to compile it)."""
        def translate(self, prompts):
            return [p.split(": ", 1)[1] for p in prompts]

    p, gt = generate(4, tmp_path / "gen", size="small")
    monkeypatch.setattr(graph, "load_model", lambda: Echo())
    monkeypatch.setattr(graph, "_maven_available", lambda: False)
    g = graph.build_graph()
    cfg = graph.job_config()
    g.invoke({"project_dir": str(p), "staging_dir": str(tmp_path / "stage"), "output_dir": str(tmp_path / "out"),
              "meta": gt["meta"], "run_maven": False, "events": []}, cfg)
    res = g.invoke(graph.Command(resume={"approved": True, "reviewer": "test"}), cfg)
    tr = res["transform"]
    assert tr["engine"] == "fine-tuned model + rule fallback"
    assert tr["model"]["model_used"] > 0 and tr["model"]["compile_check"]["status"].startswith("skipped")
    assert "Model: model drafted" in res["docs"]["markdown"] and "fallback rate" in res["docs"]["markdown"]

    def no_model():
        raise AssertionError("a retry must not load the model")

    monkeypatch.setattr(graph, "load_model", no_model)
    monkeypatch.setattr(graph, "model_installed", lambda: True)
    retry = graph.transformation_agent({**res, "retries": 1})
    assert retry["transform"]["engine"] == "rule-based transformer (retry after failed tests: rules only)"


def test_exported_pairs_are_aligned_and_noise_keeps_behaviour(project):
    ex = _export_module()
    rng = random.Random(5)
    n = 0
    for rel, text in project["rules"]["inputs"].items():
        layer = _layer(rel, project["meta"])
        if layer not in MODEL_LAYERS:
            continue
        tgt = (project["rules_dir"] / project["rules"]["file_map"][rel]).read_text()
        pairs = ex.class_pairs(layer, text, tgt, None)
        assert pairs and pairs[0]["kind"] == "header"
        renamed = ex.rename_locals(text, rng)
        assert not _PARSER.parse(renamed.encode()).root_node.has_error
        assert class_name(renamed) == class_name(text)
        for keep in ("request", "response", "out"):                 # names the rules match on
            assert len(re.findall(rf"\b{keep}\b", renamed)) == len(re.findall(rf"\b{keep}\b", text))
        n += renamed != text
        noisy = ex.reformat(text, rng)
        assert noisy.replace("/* legacy */", "").split() == text.split()
    assert n > 0


def test_compact_model_file_gives_the_quantized_model_back(tmp_path, monkeypatch):
    """PR3/PR5: model-int8.pt is read without the 32-bit weights, and only for the checkpoint it was made from."""
    torch = pytest.importorskip("torch")
    transformers = pytest.importorskip("transformers")
    from codebridge.transform.compact_model import COMPACT_FILE, load_compact, quantize, save_compact
    monkeypatch.delenv("CODEBRIDGE_MODEL_COMPACT", raising=False)
    torch.manual_seed(2)
    cfg = transformers.T5Config(vocab_size=50, d_model=32, d_ff=64, d_kv=8, num_layers=2, num_heads=2,
                                decoder_start_token_id=0, pad_token_id=0, eos_token_id=1)
    model = transformers.T5ForConditionalGeneration(cfg).eval()
    model.save_pretrained(tmp_path)
    assert load_compact(tmp_path, torch) is None                    # not made yet
    save_compact(tmp_path, torch)
    small = load_compact(tmp_path, torch)
    src, dec = torch.tensor([[5, 9, 7, 30, 1]]), torch.tensor([[0, 12, 4]])
    with torch.no_grad():
        want = quantize(model, torch)(input_ids=src, decoder_input_ids=dec).logits
        assert torch.equal(small(input_ids=src, decoder_input_ids=dec).logits, want)
    assert (tmp_path / COMPACT_FILE).stat().st_size < (tmp_path / "model.safetensors").stat().st_size
    monkeypatch.setenv("CODEBRIDGE_MODEL_COMPACT", "0")
    assert load_compact(tmp_path, torch) is None
    monkeypatch.delenv("CODEBRIDGE_MODEL_COMPACT")
    torch.manual_seed(3)
    transformers.T5ForConditionalGeneration(cfg).save_pretrained(tmp_path)      # trained again
    assert load_compact(tmp_path, torch) is None


def test_a_repeated_unit_is_drafted_once():
    class Counting(mt.CodeT5Transformer):
        def __init__(self):
            self.done, self.calls = {}, []

        def _draft(self, p):
            self.calls.append(p)
            return p.upper()

    m = Counting()
    assert m.translate(["a", "b", "a"]) == ["A", "B", "A"] and m.translate(["b"]) == ["B"] and m.calls == ["a", "b"]
