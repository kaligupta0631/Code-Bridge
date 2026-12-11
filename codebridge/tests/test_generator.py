import hashlib
import keyword

import pytest

from codebridge.generator.domains import DOMAINS, EXTRA_FIELDS
from codebridge.generator.generate import (CRUD_OPS, DIFFICULTIES, PREDICATES, SIZES, Namer, WEB_STYLES,
                                           build_spec, feature_counts, generate)

JAVA_KEYWORDS = set("""abstract assert boolean break byte case catch char class const continue default do double else
enum extends final finally float for goto if implements import instanceof int interface long native new package
private protected public return short static strictfp super switch synchronized this throw throws transient try
void volatile while true false null var record""".split())
# method names the web templates emit next to the domain operation (JAX-RS resources, services)
RESERVED_METHODS = {"list", "get", "count", "byStatus", "create", "update", "setStatus", "delete", "legacyAudit",
                    "auditTrail", "invoke", "record", *PREDICATES.values()}
# fixed local names used by the web / DAO templates
TEMPLATE_LOCALS = {"op", "out", "rec", "sb", "item", "all", "conn", "ps", "rs", "st", "list", "e", "request",
                   "response", "mapping", "form", "wanted", "newStatus", "newName", "newLimitRaw", "newLevelRaw",
                   "hook", "audit", "dao", "service"}


def tree_digest(root):
    h = hashlib.sha256()
    for p in sorted(x for x in root.rglob("*") if x.is_file()):
        h.update(p.relative_to(root).as_posix().encode() + p.read_bytes())
    return h.hexdigest()


@pytest.mark.parametrize("size", list(SIZES))
def test_same_seed_gives_identical_files(tmp_path, size):
    a, _ = generate(17, tmp_path / "a", size=size)
    b, _ = generate(17, tmp_path / "b", size=size)
    assert tree_digest(a) == tree_digest(b)


def test_five_domains_with_distinct_entities():
    assert {"banking", "insurance", "logistics", "healthcare", "telecom"} <= set(DOMAINS)
    for name, pack in DOMAINS.items():
        ents = pack["entities"]
        assert len(ents) >= max(hi for hi in (s["entities"][1] for s in SIZES.values())), name
        for key in ("name", "path", "table"):
            assert len({e[key] for e in ents}) == len(ents), (name, key)
    assert len(EXTRA_FIELDS) >= max(s["extra_fields"][1] for s in SIZES.values())


@pytest.mark.parametrize("domain", sorted(DOMAINS))
def test_domain_names_compile_safely(domain):
    """Ops and fields become Java identifiers next to fixed template names; clashes would not compile."""
    extra = {f for f, _ in EXTRA_FIELDS}
    for e in DOMAINS[domain]["entities"]:
        core = [e[k] for k in ("id_field", "name_field", "num_field", "level_field", "status_field")]
        assert len(set(core)) == 5 and not set(core) & extra, e["name"]
        assert e["op"] not in RESERVED_METHODS and e["op"] not in JAVA_KEYWORDS, e["op"]
        for style in ("camel", "hungarian", "abbrev"):
            nm = Namer(style)
            names = [nm.var(e["name"][0].lower() + e["name"][1:], "o"), nm.var(e["param"], "double"),
                     nm.var(e["tier_label"], "double"), nm.var("id", "String"), nm.var("result", "String")]
            assert len(set(names)) == len(names), (e["name"], style, names)
            for n in names:
                assert n.isidentifier() and n not in JAVA_KEYWORDS and n not in TEMPLATE_LOCALS, (e["name"], n)
            assert not keyword.iskeyword(names[1])


def test_size_knob_reaches_srs_range(tmp_path):
    locs = {size: [generate(s, tmp_path / size, size=size)[1]["meta"]["loc_main"] for s in range(3)]
            for size in SIZES}
    assert max(locs["small"]) < min(locs["medium"])
    assert min(locs["medium"]) >= 3000          # FR-G12: 3,000 to 8,000 lines
    assert min(locs["large"]) >= 5000 and max(locs["large"]) <= 8000


def test_unknown_size_is_rejected():
    with pytest.raises(ValueError):
        build_spec(1, size="huge")


@pytest.mark.parametrize("seed", range(8))
def test_every_project_mixes_styles_and_has_a_copy_paste_block(seed):
    spec = build_spec(seed, size="small")
    assert {e.web_style for e in spec.entities} == set(WEB_STYLES)             # FR-G3
    assert any(e.data_access == "web_jdbc" or e.audit_copy for e in spec.entities)  # FR-G6 copy-paste
    for e in spec.entities:
        assert e.crud == sorted(e.crud, key=CRUD_OPS.index)
        assert e.data_access == "dao" or e.web_style in ("servlet", "struts")
        assert not e.audit_copy or {"deleteById", "updateStatus"} & set(e.crud)


def test_jdbc_in_servlet_style_is_labelled(tmp_path):
    for seed in range(20):
        spec = build_spec(seed, size="small")
        jdbc = [e for e in spec.entities if e.data_access == "web_jdbc"]
        if jdbc:
            break
    p, gt = generate(seed, tmp_path, size="small")
    e = jdbc[0]
    suffix = "Servlet" if e.web_style == "servlet" else "Action"
    web = (next(p.rglob(f"{e.meta['name']}{suffix}.java"))).read_text()
    assert "DbUtil.getConnection()" in web and "loadRecord(" in web and "loadAllRecords()" in web
    dao = next(p.rglob(f"{e.meta['name']}Dao.java")).read_text()
    assert "findById" not in dao and "findAll" not in dao
    clones = [s for s in gt["smells"] if s["type"] == "copy_paste" and s["class"] == f"{e.meta['name']}{suffix}"]
    assert len(clones) == 2
    assert {x["name"] for x in gt["meta"]["entities"] if x["data_access"] == "web_jdbc"} == {
        x.meta["name"] for x in jdbc}


# ---------------------------------------------------------------------------- difficulty (FR-G16)
FEATURES = ("nested_if", "split_rule", "audit_sink", "reflection", "computed_name")


def test_easy_is_the_default_and_adds_nothing(tmp_path):
    p, gt = generate(9, tmp_path, size="small")
    assert gt["meta"]["difficulty"] == "easy" and not any(gt["meta"]["features"].values())
    assert not list(p.rglob("*AuditSink.java"))
    assert all(r["form"] == "plain" for r in gt["business_rules"])


def test_unknown_difficulty_is_rejected():
    with pytest.raises(ValueError):
        build_spec(1, difficulty="brutal")


@pytest.mark.parametrize("seed", range(6))
def test_difficulty_keeps_the_base_project(seed):
    """The features come from their own RNG, so only the FR-G16 knobs differ between levels."""
    base = build_spec(seed, size="small")
    for level in DIFFICULTIES:
        spec = build_spec(seed, size="small", difficulty=level)
        assert [e.meta["name"] for e in spec.entities] == [e.meta["name"] for e in base.entities]
        assert [[(r.id, r.shape, r.params) for r in e.rules] for e in spec.entities] == \
               [[(r.id, r.shape, r.params) for r in e.rules] for e in base.entities]
        assert spec.deps == base.deps and spec.naming == base.naming


@pytest.mark.parametrize("seed", range(6))
def test_harder_levels_carry_every_feature(seed):
    for level in ("moderate", "hard"):
        f = feature_counts(build_spec(seed, size="small", difficulty=level))
        assert all(f[k] >= 1 for k in FEATURES[:4]), (level, f)
        assert (f["computed_name"] >= 1) == (level == "hard"), (level, f)


@pytest.mark.parametrize("level", ["moderate", "hard"])
def test_harder_levels_are_deterministic(tmp_path, level):
    a, _ = generate(17, tmp_path / "a", size="small", difficulty=level)
    b, _ = generate(17, tmp_path / "b", size="small", difficulty=level)
    assert a.name.endswith(f"-small-{level}") and tree_digest(a) == tree_digest(b)


def test_hard_ground_truth_records_the_features(tmp_path):
    p, gt = generate(4, tmp_path, size="small", difficulty="hard")
    split = [r for r in gt["business_rules"] if r["form"] == "split"]
    assert split and all(r["predicate"]["method"] == PREDICATES[r["shape"]] for r in split)
    for r in split:  # the predicate lives in the same service file, after the rule's if
        lines = (p / r["predicate"]["file"]).read_text().split("\n")
        assert r["predicate"]["file"] == r["file"] and r["predicate"]["start_line"] > r["end_line"]
        assert f"private boolean {r['predicate']['method']}(" in lines[r["predicate"]["start_line"] - 1]
        assert f"{r['predicate']['method']}(" in lines[r["start_line"] - 1]
    nested = [r for r in gt["business_rules"] if r["form"] == "nested"]
    assert nested and all(r["shape"] == "combo" and r["end_line"] - r["start_line"] == 4 for r in nested)
    dead = {d["symbol"] for d in gt["dead_code"]}
    used = {e["audit_sink"] for e in gt["meta"]["entities"] if e["audit_sink"]}
    assert "MailAuditSink" in dead
    assert {"ConsoleAuditSink", "FileAuditSink"} - dead == {{"console": "ConsoleAuditSink",
                                                             "file": "FileAuditSink"}[u] for u in used}
    trail = {e["name"] for e in gt["meta"]["entities"] if e["trail_call"]}
    for e in gt["meta"]["entities"]:
        assert (f"{e['name']}Service.auditTrail" in dead) == (e["name"] not in trail)
