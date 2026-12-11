import importlib.util
from pathlib import Path

from codebridge.generator.generate import generate
from codebridge.generator.similarity import jaccard, java_tokens, shingles

ROOT = Path(__file__).resolve().parents[1]


def _script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_tokens_skip_comments_and_keep_strings():
    assert java_tokens('a = "x // y"; // gone\n/* gone */ b++;') == ["a", "=", '"x // y"', ";", "b", "+", "+", ";"]


def test_similarity_is_one_for_identical_and_lower_across_domains(tmp_path):
    a, _ = generate(1, tmp_path / "a", domain="banking", size="small")
    b, _ = generate(1, tmp_path / "b", domain="banking", size="small")
    c, _ = generate(1, tmp_path / "c", domain="telecom", size="small")
    sa = shingles(a)
    assert jaccard(sa, shingles(b)) == 1.0
    assert jaccard(sa, shingles(c)) < 0.4


def test_dataset_manifest_is_deterministic(tmp_path):
    mk = _script("make_dataset")
    m1 = mk.build(3, 0, "small", "banking", tmp_path / "one", threshold=0.6)
    m2 = mk.build(3, 0, "small", "banking", tmp_path / "two", threshold=0.6)
    assert [p["sha256"] for p in m1["projects"]] == [p["sha256"] for p in m2["projects"]]
    assert m1["summary"]["projects"] == 3 and all(p["max_similarity"] <= 0.6 for p in m1["projects"])


def test_too_similar_project_is_deleted_and_reseeded(tmp_path, monkeypatch):
    mk = _script("make_dataset")
    calls = iter([0.95])  # the first comparison (slot 1 against slot 0) is a near-copy, later ones are not
    monkeypatch.setattr(mk, "jaccard", lambda a, b: next(calls, 0.1))
    m = mk.build(2, 0, "small", "banking", tmp_path, threshold=0.6)
    assert [r["seed"] for r in m["rejected"]] == [1]
    assert [p["seed"] for p in m["projects"]] == [0, 1 + mk.RESEED_STRIDE]
    assert m["projects"][1]["attempts"] == 2
    assert not (tmp_path / "banking-legacy-1-small").exists()      # the rejected copy is removed
    assert (tmp_path / m["projects"][1]["dir"]).exists()
