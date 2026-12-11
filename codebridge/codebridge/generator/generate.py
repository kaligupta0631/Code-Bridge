"""CodeBridge Generator: zero-LLM, seeded, template-driven legacy Java EE projects.

Pipeline:  seed -> ProjectSpec (all random choices) -> templates -> files + ground truth.

Every template wraps the code it emits in marker comments:

    //@@B <kind> key=value ...
    ...java code...
    //@@E

`finalize()` strips the markers and records the exact line span of every
marked region. That is how the ground truth is exact by construction: the code
that injects a smell / dead method / business rule is the same code that
records its location. Kinds: method, dead, rule, smell, class.

Two smells are defined by size thresholds rather than injected on purpose:
long_method (> LONG_METHOD_LINES lines) and god_class (>= GOD_CLASS_METHODS
methods or > GOD_CLASS_LINES lines, data classes excluded). Once the size knob
makes classes bigger, templates cross these thresholds, so `threshold_smells()`
records them from the generator's own method markers and class span.

Size knob (FR-G12): `size` is one of SIZES. It sets how many entities, filler
columns and CRUD operations a project gets; medium and large land in the
3,000 to 8,000 line range the SRS asks for.
"""
from __future__ import annotations

import json
import random
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .domains import DOMAINS, EXTRA_FIELDS, SAFE_DEPS, STRUTS_DEP, VULNERABLE_DEPS

GENERATOR_VERSION = "0.4.0"

# (min, max) ranges drawn per project / per entity
SIZES = {
    "small": {"entities": (4, 6), "extra_fields": (4, 8), "crud": (1, 2)},
    "medium": {"entities": (8, 10), "extra_fields": (8, 12), "crud": (3, 5)},
    "large": {"entities": (11, 12), "extra_fields": (14, 20), "crud": (5, 6)},
}
DEFAULT_SIZE = "medium"
WEB_STYLES = ["servlet", "struts", "jaxrs"]
CRUD_OPS = ("insert", "update", "updateStatus", "deleteById", "countAll", "findByStatus")
WEB_JDBC_RATE = 0.35     # servlet/struts entities that run JDBC inside the web class (FR-G4)
AUDIT_COPY_RATE = 0.25   # DAOs with a copy-pasted audit block (FR-G6)

# Difficulty levels (FR-G16): per-feature probabilities. "easy" draws nothing extra, so its output
# equals generator 0.2.0. Features are drawn from a separate RNG and each non-easy project gets
# every feature at least once.
#   nested_if      combo rule written as two nested ifs instead of one condition with &&
#   split_rule     rule condition moved into a private boolean predicate method
#   audit_sink     web class logs through the AuditSink interface (several implementations, one dead)
#   reflection     LegacyHelper.invoke(service, "auditTrail", rec): a method reached only by name
#   computed_name  ...with the name built by concatenation, so it cannot be resolved statically
DIFFICULTIES = {
    "easy": {"nested_if": 0.0, "split_rule": 0.0, "audit_sink": 0.0, "reflection": 0.0, "computed_name": 0.0},
    "moderate": {"nested_if": 0.4, "split_rule": 0.3, "audit_sink": 0.4, "reflection": 0.3, "computed_name": 0.0},
    "hard": {"nested_if": 0.8, "split_rule": 0.6, "audit_sink": 0.8, "reflection": 0.6, "computed_name": 0.5},
}
DEFAULT_DIFFICULTY = "easy"
PREDICATES = {"min": "isNonPositive", "status": "isBlocked", "gt_field": "exceedsRecordLimit",
              "combo": "needsHigherLevel"}

# analyzer thresholds (SRS FR-A7); the generator records smells that cross them
LONG_METHOD_LINES = 40
GOD_CLASS_METHODS = 9
GOD_CLASS_LINES = 200


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
def cap(s: str) -> str:
    return s[0].upper() + s[1:]


def snake_up(s: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", s).upper()


def abbrev(s: str) -> str:
    """Legacy-style abbreviation: amount -> amnt, principal -> prncpl."""
    if len(s) <= 4:
        return s
    head, rest = s[0], s[1:]
    rest = re.sub(r"[aeiou]", "", rest)
    return (head + rest)[:6]


class Namer:
    """Variable naming style. Changes surface form so projects are not near-copies."""

    def __init__(self, style: str):
        self.style = style

    def var(self, base: str, jtype: str) -> str:
        if self.style == "hungarian":
            prefix = {"String": "str", "double": "d", "int": "n"}.get(jtype, "o")
            return prefix + cap(base)
        if self.style == "abbrev":
            return abbrev(base)
        return base


def finalize(text: str):
    """Strip //@@ markers, return (clean_text, annotations with 1-based line spans)."""
    out, stack, anns = [], [], []
    for line in text.split("\n"):
        s = line.strip()
        if s.startswith("//@@B"):
            parts = s[5:].split()
            attrs = dict(p.split("=", 1) for p in parts[1:])
            stack.append((parts[0], attrs, len(out) + 1))
        elif s == "//@@E":
            kind, attrs, start = stack.pop()
            anns.append({"kind": kind, "attrs": attrs, "start": start, "end": len(out)})
        else:
            out.append(line)
    assert not stack, "unclosed marker"
    return "\n".join(out).rstrip() + "\n", anns


# ----------------------------------------------------------------------------
# spec
# ----------------------------------------------------------------------------
@dataclass
class RuleSpec:
    id: str
    shape: str  # min | status | gt_field | combo | tier
    params: dict = field(default_factory=dict)
    form: str = "plain"  # plain | nested (combo only) | split (condition in a predicate method)


@dataclass
class EntitySpec:
    meta: dict
    web_style: str
    rules: list
    sql_concat: bool
    swallow_findall: bool
    dead_private: bool
    dead_dao_chain: bool
    dead_branch: bool
    static_mutable: bool
    extra_fields: list = field(default_factory=list)
    crud: list = field(default_factory=list)   # subset of CRUD_OPS, in CRUD_OPS order
    data_access: str = "dao"                   # dao | web_jdbc (JDBC inside the servlet/action)
    audit_copy: bool = False                   # DAO audit block copy-pasted into two methods
    audit_sink: str | None = None              # console | file: web class logs through AuditSink
    trail_call: str | None = None              # literal | computed: reflective call to auditTrail

    @property
    def audit_host(self) -> str | None:
        """Second DAO method that receives the copy-pasted audit block (logOperation has the first)."""
        if not self.audit_copy:
            return None
        return "deleteById" if "deleteById" in self.crud else "updateStatus"


@dataclass
class ProjectSpec:
    seed: int
    domain: str
    company: str
    package: str
    naming: str
    inline_constants: bool
    entities: list
    deps: list
    describe_cases: int
    size: str = DEFAULT_SIZE
    difficulty: str = DEFAULT_DIFFICULTY

    @property
    def sinks_used(self) -> set:
        return {e.audit_sink for e in self.entities if e.audit_sink}

    @property
    def uses_reflection(self) -> bool:
        return any(e.trail_call for e in self.entities)

    @property
    def uses_level_parser(self) -> bool:
        """LegacyHelper.parseLevel is called only by create/update handlers."""
        return any({"insert", "update"} & set(e.crud) for e in self.entities)


def build_spec(seed: int, domain: str | None = None, size: str = DEFAULT_SIZE,
               difficulty: str = DEFAULT_DIFFICULTY) -> ProjectSpec:
    if size not in SIZES:
        raise ValueError(f"unknown size {size!r}; choose from {sorted(SIZES)}")
    if difficulty not in DIFFICULTIES:
        raise ValueError(f"unknown difficulty {difficulty!r}; choose from {list(DIFFICULTIES)}")
    knobs = SIZES[size]
    rng = random.Random(seed)
    domain = domain or rng.choice(sorted(DOMAINS))
    pack = DOMAINS[domain]
    n_ent = rng.randint(*knobs["entities"])
    metas = rng.sample(pack["entities"], n_ent)
    styles = [rng.choice(WEB_STYLES) for _ in metas]
    # every project mixes all three web styles (FR-G3)
    for pos, style in zip(rng.sample(range(n_ent), 3), rng.sample(WEB_STYLES, 3)):
        styles[pos] = style
    static_idx = rng.randrange(n_ent)
    entities, rid = [], 1
    for i, m in enumerate(metas):
        optional = rng.sample(["status", "gt_field", "combo"], rng.choice([2, 3]))
        shapes = ["min"] + optional
        rng.shuffle(shapes)
        shapes.append("tier")
        rules = []
        for sh in shapes:
            p = {}
            if sh == "combo":
                p = {"limit": rng.choice(range(10000, 55000, 5000)), "min_level": rng.choice([2, 3])}
            if sh == "tier":
                p = {"threshold": rng.choice(range(5000, 21000, 1000)),
                     "rate": rng.choice([0.005, 0.01, 0.015, 0.02]),
                     "flat": rng.choice([10, 15, 25, 50])}
            rules.append(RuleSpec(f"R{rid:02d}", sh, p))
            rid += 1
        crud = sorted(rng.sample(CRUD_OPS, rng.randint(*knobs["crud"])), key=CRUD_OPS.index)
        web_jdbc = styles[i] != "jaxrs" and rng.random() < WEB_JDBC_RATE
        entities.append(EntitySpec(
            meta=m, web_style=styles[i], rules=rules,
            sql_concat=rng.random() < 0.5, swallow_findall=rng.random() < 0.5,
            dead_private=rng.random() < 0.7, dead_dao_chain=rng.random() < 0.6,
            dead_branch=rng.random() < 0.5, static_mutable=(i == static_idx),
            extra_fields=rng.sample(EXTRA_FIELDS, rng.randint(*knobs["extra_fields"])),
            crud=crud, data_access="web_jdbc" if web_jdbc else "dao",
            audit_copy=bool({"deleteById", "updateStatus"} & set(crud)) and rng.random() < AUDIT_COPY_RATE))
    if not any(e.sql_concat for e in entities):
        entities[0].sql_concat = True
    # at least one copy-paste block per project (FR-G6): JDBC-in-web classes carry one naturally
    if not any(e.data_access == "web_jdbc" or e.audit_copy for e in entities):
        e = entities[rng.randrange(n_ent)]
        e.audit_copy = True
        if not {"deleteById", "updateStatus"} & set(e.crud):
            e.crud = sorted(e.crud + ["deleteById"], key=CRUD_OPS.index)
    deps = rng.sample(VULNERABLE_DEPS, rng.choice([3, 4, 5])) + [rng.choice(SAFE_DEPS)]
    if "struts" in styles:
        deps.append(STRUTS_DEP)
    spec = ProjectSpec(seed=seed, domain=domain, company=pack["company"],
                       package=f"com.{pack['company']}.{domain}",
                       naming=rng.choice(["camel", "hungarian", "abbrev"]),
                       inline_constants=rng.random() < 0.5, entities=entities, deps=deps,
                       describe_cases=rng.randint(12, 24), size=size, difficulty=difficulty)
    if difficulty != "easy":
        apply_difficulty(spec, DIFFICULTIES[difficulty], random.Random(seed * 1_000_003 + 0xD1F))
    return spec


def apply_difficulty(spec: ProjectSpec, rates: dict, rng: random.Random) -> None:
    """Turn on the FR-G16 features. Uses its own RNG so the base project is unchanged."""
    ents = spec.entities
    for e in ents:
        for r in e.rules:
            if r.shape == "combo" and rng.random() < rates["nested_if"]:
                r.form = "nested"
            elif r.shape in PREDICATES and rng.random() < rates["split_rule"]:
                r.form = "split"
        if rng.random() < rates["audit_sink"]:
            e.audit_sink = rng.choice(["console", "file"])
        if rng.random() < rates["reflection"]:
            e.trail_call = "computed" if rng.random() < rates["computed_name"] else "literal"
    # every feature at least once per project, so each difficulty measures all of them
    combos = [r for e in ents for r in e.rules if r.shape == "combo"]
    if combos and not any(r.form == "nested" for r in combos):
        rng.choice(combos).form = "nested"
    plain = [r for e in ents for r in e.rules if r.shape in PREDICATES and r.form == "plain"]
    if plain and not any(r.form == "split" for e in ents for r in e.rules):
        rng.choice(plain).form = "split"
    if not any(e.audit_sink for e in ents):
        rng.choice(ents).audit_sink = "console"
    if not any(e.trail_call for e in ents):
        rng.choice(ents).trail_call = "literal"
    if rates["computed_name"] and not any(e.trail_call == "computed" for e in ents):
        rng.choice([e for e in ents if e.trail_call]).trail_call = "computed"


# ----------------------------------------------------------------------------
# reference semantics (the Python "oracle" used to write characterization tests)
# ----------------------------------------------------------------------------
def rule_outcome(e: EntitySpec, rule: RuleSpec) -> str:
    m = e.meta
    return {
        "min": f"REJECTED:INVALID_{snake_up(m['param'])}",
        "status": f"REJECTED:{m['name'].upper()}_BLOCKED",
        "gt_field": f"REJECTED:EXCEEDS_{snake_up(m['num_field'])}",
        "combo": f"REJECTED:{snake_up(m['level_field'])}_TOO_LOW",
        "tier": f"OK:{m['tier_label']}=<computed>",
    }[rule.shape]


def reference_eval(e: EntitySpec, num: float, level: int, status: str, p: float) -> str:
    for r in e.rules:
        if r.shape == "min" and p <= 0:
            return rule_outcome(e, r)
        if r.shape == "status" and status == "BLOCKED":
            return rule_outcome(e, r)
        if r.shape == "gt_field" and p > num:
            return rule_outcome(e, r)
        if r.shape == "combo" and p > r.params["limit"] and level < r.params["min_level"]:
            return rule_outcome(e, r)
        if r.shape == "tier":
            v = p * r.params["rate"] if p > r.params["threshold"] else float(r.params["flat"])
            return f"OK:{e.meta['tier_label']}={v:.2f}"
    raise AssertionError("no tier rule")


def characterization_cases(e: EntitySpec):
    """Inputs chosen to hit every rule and both sides of every boundary."""
    base = dict(num=1_000_000.0, level=5, status="ACTIVE")
    cases = []

    def add(why, p, **over):
        st = {**base, **over}
        cases.append({"why": why, "num": st["num"], "level": st["level"], "status": st["status"],
                      "param": float(p), "expected": reference_eval(e, st["num"], st["level"], st["status"], p)})

    for r in e.rules:
        if r.shape == "min":
            add("non-positive input", 0)
            add("smallest valid input", 100)
        elif r.shape == "status":
            add("blocked record", 100, status="BLOCKED")
        elif r.shape == "gt_field":
            add("input above record limit", 200, num=150.0)
            add("input equal to record limit", 200, num=200.0)
        elif r.shape == "combo":
            L, K = r.params["limit"], r.params["min_level"]
            add("large input, low level", L + 100, level=K - 1)
            add("large input, sufficient level", L + 100, level=K)
            add("input at limit, low level", L, level=K - 1)
        elif r.shape == "tier":
            t = r.params["threshold"]
            add("tier boundary", t)
            add("above tier threshold", t + 100)
    return cases


# ----------------------------------------------------------------------------
# templates
# ----------------------------------------------------------------------------
JTYPES = {"id_field": "String", "name_field": "String", "num_field": "double",
          "level_field": "int", "status_field": "String"}


def fields_of(m, extra=()):
    return [(m[k], t) for k, t in JTYPES.items()] + list(extra)


def render_model(spec, e):
    m, E = e.meta, e.meta["name"]
    out = [f"package {spec.package}.model;", "", "import java.io.Serializable;", "",
           f"public class {E} implements Serializable {{", ""]
    allf = fields_of(m, e.extra_fields)
    for f, t in allf:
        out.append(f"    private {t} {f};")
    out += ["", f"//@@B method name={E} cc=1", f"    public {E}() {{", "    }", "//@@E", ""]
    for f, t in allf:
        out += [f"//@@B method name=get{cap(f)} cc=1", f"    public {t} get{cap(f)}() {{",
                f"        return {f};", "    }", "//@@E", "",
                f"//@@B method name=set{cap(f)} cc=1", f"    public void set{cap(f)}({t} {f}) {{",
                f"        this.{f} = {f};", "    }", "//@@E", ""]
    csv = ' + "," + '.join(f for f, _ in allf)
    out += ["//@@B method name=toCsv cc=1", "    public String toCsv() {", f"        return {csv};",
            "    }", "//@@E", "}"]
    return "\n".join(out)


def _predicate_condition(spec, e, r, ev, pv, consts):
    """Condition of a split rule, as returned by its private boolean predicate (FR-G16).
    Returns (java condition, predicate cc, whether it holds an inline magic number)."""
    m = e.meta
    if r.shape == "min":
        return f"{pv} <= 0", 1, False
    if r.shape == "status":
        return f'"BLOCKED".equals({ev}.get{cap(m["status_field"])}())', 1, False
    if r.shape == "gt_field":
        return f"{pv} > {ev}.get{cap(m['num_field'])}()", 1, False
    L, K = r.params["limit"], r.params["min_level"]
    if spec.inline_constants:
        return f"{pv} > {L} && {ev}.get{cap(m['level_field'])}() < {K}", 2, True
    ln, kn = f"{snake_up(m['param'])}_REVIEW_LIMIT", f"MIN_{snake_up(m['level_field'])}"
    consts += [f"    private static final double {ln} = {L};", f"    private static final int {kn} = {K};"]
    return f"{pv} > {ln} && {ev}.get{cap(m['level_field'])}() < {kn}", 2, False


def render_service(spec, e, nm: Namer):
    m, E = e.meta, e.meta["name"]
    ev, pv = nm.var(E[0].lower() + E[1:], "o"), nm.var(m["param"], "double")
    tv = nm.var(m["tier_label"], "double")
    inline = spec.inline_constants
    consts, body = [], []
    cc = 1
    if e.dead_branch:
        consts.append("    private static final boolean DEBUG_MODE = false;")
        body += [f"//@@B dead kind=branch symbol={E}Service.{m['op']}#debug",
                 "        if (DEBUG_MODE) {",
                 f'            System.out.println("debug {m["op"]}: " + {pv});',
                 "        }", "//@@E"]
        cc += 1
    preds = []  # split rules: (rule, predicate condition, predicate cc, magic literal inline?)
    for r in e.rules:
        rattrs = f"rule id={r.id} shape={r.shape} form={r.form}"
        smell_open = []
        if r.form == "split":
            cond, pcc, magic = _predicate_condition(spec, e, r, ev, pv, consts)
            preds.append((r, cond, pcc, magic))
            code = [f"        if ({PREDICATES[r.shape]}({ev}, {pv})) {{", f'            return "{rule_outcome(e, r)}";',
                    "        }"]
            cc += 1
        elif r.shape == "min":
            code = [f"        if ({pv} <= 0) {{", f'            return "{rule_outcome(e, r)}";', "        }"]
            cc += 1
        elif r.shape == "status":
            code = [f'        if ("BLOCKED".equals({ev}.get{cap(m["status_field"])}())) {{',
                    f'            return "{rule_outcome(e, r)}";', "        }"]
            cc += 1
        elif r.shape == "gt_field":
            code = [f"        if ({pv} > {ev}.get{cap(m['num_field'])}()) {{",
                    f'            return "{rule_outcome(e, r)}";', "        }"]
            cc += 1
        elif r.shape == "combo":
            L, K = r.params["limit"], r.params["min_level"]
            ln, kn = f"{snake_up(m['param'])}_REVIEW_LIMIT", f"MIN_{snake_up(m['level_field'])}"
            if inline:
                lv, kv = str(L), str(K)
                smell_open = ["//@@B smell type=magic_number"]
            else:
                consts += [f"    private static final double {ln} = {L};", f"    private static final int {kn} = {K};"]
                lv, kv = ln, kn
            if r.form == "nested":
                code = [f"        if ({pv} > {lv}) {{", f"            if ({ev}.get{cap(m['level_field'])}() < {kv}) {{",
                        f'                return "{rule_outcome(e, r)}";', "            }", "        }"]
            else:
                code = [f"        if ({pv} > {lv} && {ev}.get{cap(m['level_field'])}() < {kv}) {{",
                        f'            return "{rule_outcome(e, r)}";', "        }"]
            cc += 2
        else:  # tier
            t, rate, flat = r.params["threshold"], r.params["rate"], r.params["flat"]
            lab = snake_up(m["tier_label"])
            if inline:
                tn, rn, fn = str(t), str(rate), str(flat)
                smell_open = ["//@@B smell type=magic_number"]
            else:
                consts += [f"    private static final double {lab}_THRESHOLD = {t};",
                           f"    private static final double {lab}_RATE = {rate};",
                           f"    private static final double FLAT_{lab} = {flat};"]
                tn, rn, fn = f"{lab}_THRESHOLD", f"{lab}_RATE", f"FLAT_{lab}"
            body.append(f"        double {tv};")
            code = [f"        if ({pv} > {tn}) {{", f"            {tv} = {pv} * {rn};", "        } else {",
                    f"            {tv} = {fn};", "        }"]
            cc += 1
        body += smell_open + [f"//@@B {rattrs}"] + code + ["//@@E"] + (["//@@E"] if smell_open else [])
    if e.static_mutable:
        body.append(f"        CACHE.put({ev}.get{cap(m['id_field'])}(), Double.valueOf({tv}));")
    body.append(f'        return "OK:{m["tier_label"]}=" + LegacyHelper.fmt({tv});')

    out = [f"package {spec.package}.service;", "", f"import {spec.package}.model.{E};",
           f"import {spec.package}.util.LegacyHelper;"]
    if e.static_mutable:
        out += ["import java.util.HashMap;", "import java.util.Map;"]
    out += ["", f"public class {E}Service {{", ""] + consts
    if e.static_mutable:
        out += ["//@@B smell type=static_mutable", "    public static Map CACHE = new HashMap();", "//@@E"]
    out += ["", f"//@@B method name={m['op']} cc={cc}",
            f"    public String {m['op']}({E} {ev}, double {pv}) {{"] + body + ["    }", "//@@E"]
    for r, cond, pcc, magic in preds:
        ret = f"        return {cond};"
        out += ["", f"//@@B pred id={r.id}", f"//@@B method name={PREDICATES[r.shape]} cc={pcc}",
                f"    private boolean {PREDICATES[r.shape]}({E} {ev}, double {pv}) {{"] + (
            ["//@@B smell type=magic_number", ret, "//@@E"] if magic else [ret]) + ["    }", "//@@E", "//@@E"]
    if spec.uses_reflection:
        # reached only through LegacyHelper.invoke(service, "auditTrail", ...) from the web class
        trail = [f"//@@B method name=auditTrail cc=1", f"    public String auditTrail({E} {ev}) {{",
                 f'        return "TRAIL " + {ev}.get{cap(m["id_field"])}() + " " + {ev}.get{cap(m["status_field"])}();',
                 "    }", "//@@E"]
        if not e.trail_call:
            trail = [f"//@@B dead kind=method symbol={E}Service.auditTrail"] + trail + ["//@@E"]
        out += [""] + trail
    if e.dead_private:
        out += ["", f"//@@B dead kind=method symbol={E}Service.legacyAudit",
                "//@@B method name=legacyAudit cc=2",
                f"    private String legacyAudit({E} {ev}) {{",
                f"        if ({ev} == null) {{", '            return "";', "        }",
                f'        return {ev}.get{cap(m["id_field"])}() + "|" + {ev}.get{cap(m["status_field"])}();',
                "    }", "//@@E", "//@@E"]
    out.append("}")
    return "\n".join(out)


SQL_GET = {"String": "getString", "double": "getDouble", "int": "getInt"}
SQL_SET = {"String": "setString", "double": "setDouble", "int": "setInt"}
RETHROW = ["        } catch (SQLException e) {", "            throw new RuntimeException(e);"]
SWALLOW = ["//@@B smell type=swallowed_exception", "        } catch (SQLException e) {",
           "            e.printStackTrace();", "//@@E"]


def jdbc_try(body: list, catch: list | None = None) -> list:
    """Connection / try / catch / finally boilerplate shared by every JDBC method (cc +1 for the catch)."""
    return (["        Connection conn = null;", "        try {", "            conn = DbUtil.getConnection();"]
            + body + (catch or RETHROW) + ["        } finally {", "            DbUtil.close(conn);", "        }"])


def by_id_query(e, idv: str) -> list:
    """SELECT one row by id: string-built (sql_concat smell) or a PreparedStatement."""
    tbl, idcol = e.meta["table"], snake_up(e.meta["id_field"])
    if e.sql_concat:
        return ["//@@B smell type=sql_concat",
                "            Statement st = conn.createStatement();",
                f"            ResultSet rs = st.executeQuery(\"SELECT * FROM {tbl} WHERE {idcol} = '\" + {idv} + \"'\");",
                "//@@E"]
    return [f'            PreparedStatement ps = conn.prepareStatement("SELECT * FROM {tbl} WHERE {idcol} = ?");',
            f"            ps.setString(1, {idv});", "            ResultSet rs = ps.executeQuery();"]


def audit_block(idv: str) -> list:
    """The copy-pasted audit block (copy_paste smell): 6 statements pasted into two DAO methods."""
    return ["//@@B smell type=copy_paste",
            '        String auditUser = System.getProperty("user.name", "batch");',
            '        String auditHost = System.getProperty("legacy.host", "localhost");',
            "        StringBuilder auditNote = new StringBuilder();",
            "        auditNote.append(auditUser).append('@').append(auditHost);",
            f'        auditNote.append(" ref=").append({idv});',
            '        System.out.println("AUDIT " + auditNote.toString());',
            "//@@E"]


def render_dao(spec, e, nm: Namer):
    m, E = e.meta, e.meta["name"]
    tbl, idcol = m["table"], snake_up(m["id_field"])
    scol = snake_up(m["status_field"])
    idv = nm.var("id", "String")
    allf = fields_of(m, e.extra_fields)
    in_dao = e.data_access == "dao"      # web_jdbc: the servlet/action loads records itself
    audit = lambda name: audit_block(idv) if e.audit_host and name in ("logOperation", e.audit_host) else []
    sets = "\n".join(
        f"        {E[0].lower()}.set{cap(f)}(rs.{SQL_GET[t]}(\"{snake_up(f)}\"));" for f, t in allf)
    out = [f"package {spec.package}.dao;", "",
           "import java.sql.Connection;", "import java.sql.PreparedStatement;", "import java.sql.ResultSet;",
           "import java.sql.SQLException;", "import java.sql.Statement;", "import java.util.ArrayList;",
           "import java.util.List;", f"import {spec.package}.model.{E};", f"import {spec.package}.util.DbUtil;",
           f"import {spec.package}.util.LegacyHelper;", "",
           f"public class {E}Dao {{"]
    if in_dao:
        out += ["", "//@@B method name=findById cc=3", f"    public {E} findById(String {idv}) {{"] + jdbc_try(
            by_id_query(e, idv) + ["            if (rs.next()) {", "                return mapRow(rs);", "            }",
                                   "            return null;"]) + ["    }", "//@@E"]
        out += ["", "//@@B method name=findAll cc=3", f"    public List<{E}> findAll() {{",
                f"        List<{E}> list = new ArrayList<{E}>();"] + jdbc_try(
            [f'            PreparedStatement ps = conn.prepareStatement("SELECT * FROM {tbl}");',
             "            ResultSet rs = ps.executeQuery();", "            while (rs.next()) {",
             "                list.add(mapRow(rs));", "            }"],
            SWALLOW if e.swallow_findall else None) + ["        return list;", "    }", "//@@E"]
    out += ["", "//@@B method name=logOperation cc=2",
            f"    public void logOperation(String {idv}, String result) {{"] + audit("logOperation") + jdbc_try(
        ['            PreparedStatement ps = conn.prepareStatement("INSERT INTO AUDIT_LOG (REF_ID, RESULT, CREATED_AT) VALUES (?, ?, ?)");',
         f"            ps.setString(1, {idv});", "            ps.setString(2, result);",
         "            ps.setTimestamp(3, LegacyHelper.nowStamp());", "            ps.executeUpdate();"]) + ["    }", "//@@E"]
    if in_dao or "findByStatus" in e.crud:
        out += ["", "//@@B method name=mapRow cc=1",
                f"    private {E} mapRow(ResultSet rs) throws SQLException {{", f"        {E} {E[0].lower()} = new {E}();",
                sets, f"        return {E[0].lower()};", "    }", "//@@E"]
    for op in e.crud:
        out += [""] + CRUD_RENDER[op](e, m, E, tbl, idcol, scol, idv, allf, audit(op))
    if e.dead_dao_chain:
        out += ["", f"//@@B dead kind=method symbol={E}Dao.deleteAllLegacy",
                "//@@B method name=deleteAllLegacy cc=2", "    public int deleteAllLegacy() {"] + jdbc_try(
            ["            return conn.createStatement().executeUpdate(purgeQuery());"]) + ["    }", "//@@E", "//@@E", "",
                f"//@@B dead kind=method symbol={E}Dao.purgeQuery",
                "//@@B method name=purgeQuery cc=1", "    private String purgeQuery() {",
                f'        return "DELETE FROM {tbl} WHERE {scol} = \'CLOSED\'";',
                "    }", "//@@E", "//@@E"]
    out.append("}")
    return "\n".join(out)


def _crud_insert(e, m, E, tbl, idcol, scol, idv, allf, audit):
    cols = ", ".join(snake_up(f) for f, _ in allf)
    marks = ", ".join("?" for _ in allf)
    sets = [f"            ps.{SQL_SET[t]}({i}, rec.get{cap(f)}());" for i, (f, t) in enumerate(allf, 1)]
    return (["//@@B method name=insert cc=2", f"    public int insert({E} rec) {{"] + audit + jdbc_try(
        [f'            PreparedStatement ps = conn.prepareStatement("INSERT INTO {tbl} ({cols}) VALUES ({marks})");']
        + sets + ["            return ps.executeUpdate();"]) + ["    }", "//@@E"])


def _crud_update(e, m, E, tbl, idcol, scol, idv, allf, audit):
    others = allf[1:]  # id first in fields_of(); it goes last in the WHERE clause
    assign = ", ".join(f"{snake_up(f)} = ?" for f, _ in others)
    sets = [f"            ps.{SQL_SET[t]}({i}, rec.get{cap(f)}());" for i, (f, t) in enumerate(others, 1)]
    sets.append(f"            ps.setString({len(others) + 1}, rec.get{cap(m['id_field'])}());")
    return (["//@@B method name=update cc=2", f"    public int update({E} rec) {{"] + audit + jdbc_try(
        [f'            PreparedStatement ps = conn.prepareStatement("UPDATE {tbl} SET {assign} WHERE {idcol} = ?");']
        + sets + ["            return ps.executeUpdate();"]) + ["    }", "//@@E"])


def _crud_update_status(e, m, E, tbl, idcol, scol, idv, allf, audit):
    return (["//@@B method name=updateStatus cc=2",
             f"    public int updateStatus(String {idv}, String newStatus) {{"] + audit + jdbc_try(
        [f'            PreparedStatement ps = conn.prepareStatement("UPDATE {tbl} SET {scol} = ? WHERE {idcol} = ?");',
         "            ps.setString(1, newStatus);", f"            ps.setString(2, {idv});",
         "            return ps.executeUpdate();"]) + ["    }", "//@@E"])


def _crud_delete(e, m, E, tbl, idcol, scol, idv, allf, audit):
    return (["//@@B method name=deleteById cc=2", f"    public int deleteById(String {idv}) {{"] + audit + jdbc_try(
        [f'            PreparedStatement ps = conn.prepareStatement("DELETE FROM {tbl} WHERE {idcol} = ?");',
         f"            ps.setString(1, {idv});", "            return ps.executeUpdate();"]) + ["    }", "//@@E"])


def _crud_count(e, m, E, tbl, idcol, scol, idv, allf, audit):
    return (["//@@B method name=countAll cc=3", "    public int countAll() {"] + audit + jdbc_try(
        [f'            PreparedStatement ps = conn.prepareStatement("SELECT COUNT(*) FROM {tbl}");',
         "            ResultSet rs = ps.executeQuery();", "            if (rs.next()) {",
         "                return rs.getInt(1);", "            }", "            return 0;"]) + ["    }", "//@@E"])


def _crud_find_by_status(e, m, E, tbl, idcol, scol, idv, allf, audit):
    if e.sql_concat:
        query = ["//@@B smell type=sql_concat", "            Statement st = conn.createStatement();",
                 f"            ResultSet rs = st.executeQuery(\"SELECT * FROM {tbl} WHERE {scol} = '\" + wanted + \"'\");",
                 "//@@E"]
    else:
        query = [f'            PreparedStatement ps = conn.prepareStatement("SELECT * FROM {tbl} WHERE {scol} = ?");',
                 "            ps.setString(1, wanted);", "            ResultSet rs = ps.executeQuery();"]
    return (["//@@B method name=findByStatus cc=3", f"    public List<{E}> findByStatus(String wanted) {{",
             f"        List<{E}> list = new ArrayList<{E}>();"] + audit + jdbc_try(
        query + ["            while (rs.next()) {", "                list.add(mapRow(rs));", "            }"])
            + ["        return list;", "    }", "//@@E"])


CRUD_RENDER = {"insert": _crud_insert, "update": _crud_update, "updateStatus": _crud_update_status,
               "deleteById": _crud_delete, "countAll": _crud_count, "findByStatus": _crud_find_by_status}


# ----------------------------------------------------------------------------
# web layer: servlet, Struts 1 action, JAX-RS resource
# ----------------------------------------------------------------------------
# Constraints from the rule-based transformer (rule_based.py), which must turn every
# template into a compiling @RestController:
#   * every out.print(...) is followed by `return;` / `return null;` or ends the method (T6);
#   * a request parameter is declared with `String x = request.getParameter(..)` at most once
#     per method; other uses stay inline (T5);
#   * JAX-RS endpoints use only @PathParam / @QueryParam and distinct (verb, path) pairs.
def _web_vars(e, nm: Namer) -> dict:
    m, E = e.meta, e.meta["name"]
    return dict(E=E, idv=nm.var("id", "String"), ev=nm.var(E[0].lower() + E[1:], "o"),
                pv=nm.var(m["param"], "double"), rv=nm.var("result", "String"))


def _fetch_one(e, v) -> str:
    return f"loadRecord({v['idv']})" if e.data_access == "web_jdbc" else f"dao.findById({v['idv']})"


def _csv_loop(E: str, source: str, indent: str) -> list:
    return [f"{indent}StringBuilder sb = new StringBuilder();", f"{indent}for ({E} item : {source}) {{",
            f'{indent}    sb.append(item.toCsv()).append("\\n");', f"{indent}}}"]


def _read_branches(e, v, ret: str):
    """op=list / count / status branches of doGet (servlet) or execute (Struts). Returns (lines, cc)."""
    m, E = e.meta, v["E"]
    lines = ['        if (LegacyHelper.safeEquals(op, "list")) {',
             f"            List<{E}> all = {'loadAllRecords()' if e.data_access == 'web_jdbc' else 'dao.findAll()'};"
             ] + _csv_loop(E, "all", "            ") + ["            out.print(sb.toString());", f"            {ret}", "        }"]
    cc = 2
    if "countAll" in e.crud:
        lines += ['        if (LegacyHelper.safeEquals(op, "count")) {',
                  "            out.print(String.valueOf(dao.countAll()));", f"            {ret}", "        }"]
        cc += 1
    if "findByStatus" in e.crud:
        lines += ['        if (LegacyHelper.safeEquals(op, "status")) {'] + _csv_loop(
            E, f'dao.findByStatus(request.getParameter("{m["status_field"]}"))', "            ") + [
                  "            out.print(sb.toString());", f"            {ret}", "        }"]
        cc += 2
    return lines, cc


def _bind_lines(m, target: str, req) -> list:
    """Copy the editable fields from the request onto `target` (manual form binding)."""
    return [f"            {target}.set{cap(m['name_field'])}({req(m['name_field'])});",
            f"            {target}.set{cap(m['num_field'])}(LegacyHelper.parseAmount({req(m['num_field'])}));",
            f"            {target}.set{cap(m['level_field'])}(LegacyHelper.parseLevel({req(m['level_field'])}));"]


def _write_branches(e, v, ret: str):
    """op=create / delete / setStatus (before the record is loaded) and op=update (after).
    Returns (pre_lines, pre_cc, post_lines, post_cc)."""
    m, E, idv, ev = e.meta, v["E"], v["idv"], v["ev"]
    req = lambda name: f'request.getParameter("{name}")'
    pre, pre_cc, post, post_cc = [], 0, [], 0
    if "insert" in e.crud:
        pre += ['        if (LegacyHelper.safeEquals(op, "create")) {', f"            {E} rec = new {E}();",
                f"            rec.set{cap(m['id_field'])}({idv});"] + _bind_lines(m, "rec", req) + [
               f'            rec.set{cap(m["status_field"])}("ACTIVE");', "            dao.insert(rec);",
               '            out.print("CREATED");', f"            {ret}", "        }"]
        pre_cc += 1
    if "deleteById" in e.crud:
        pre += ['        if (LegacyHelper.safeEquals(op, "delete")) {',
                f'            out.print(dao.deleteById({idv}) > 0 ? "DELETED" : "NOT_FOUND");', f"            {ret}",
                "        }"]
        pre_cc += 2
    if "updateStatus" in e.crud:
        pre += ['        if (LegacyHelper.safeEquals(op, "setStatus")) {',
                f"            dao.updateStatus({idv}, {req(m['status_field'])});", '            out.print("UPDATED");',
                f"            {ret}", "        }"]
        pre_cc += 1
    if "update" in e.crud:
        post += ['        if (LegacyHelper.safeEquals(op, "update")) {'] + _bind_lines(m, ev, req) + [
                 f"            dao.update({ev});", '            out.print("UPDATED");', f"            {ret}", "        }"]
        post_cc += 1
    return pre, pre_cc, post, post_cc


def _load_or_404(e, v, ret_null: bool) -> list:
    """Load the record by id; print NOT_FOUND and stop if it is missing."""
    E = v["E"]
    ret = "return null;" if ret_null else "return;"
    return [f"        {E} {v['ev']} = {_fetch_one(e, v)};", f"        if ({v['ev']} == null) {{",
            '            out.print("NOT_FOUND");', f"            {ret}", "        }"]


def _after_operation(e, v, indent="        ") -> list:
    """FR-G16 calls made once the operation has run: the AuditSink interface and the reflective
    LegacyHelper.invoke(service, "auditTrail", record)."""
    out = []
    if e.audit_sink:
        out.append(f"{indent}audit.record({v['idv']}, {v['rv']});")
    if e.trail_call == "literal":
        out.append(f'{indent}System.out.println(LegacyHelper.invoke(service, "auditTrail", {v["ev"]}));')
    elif e.trail_call == "computed":
        out += [f'{indent}String hook = System.getProperty("audit.hook", "Trail");',
                f'{indent}System.out.println(LegacyHelper.invoke(service, "audit" + hook, {v["ev"]}));']
    return out


def _operate(e, v) -> list:
    m = e.meta
    return [f'        double {v["pv"]} = LegacyHelper.parseAmount(request.getParameter("{m["param"]}"));',
            f"        String {v['rv']} = service.{m['op']}({v['ev']}, {v['pv']});",
            f"        dao.logOperation({v['idv']}, {v['rv']});"] + _after_operation(e, v) + [
            f"        System.out.println(LegacyHelper.describe({v['rv']}));", f"        out.print({v['rv']});"]


def _web_jdbc_methods(e, v) -> list:
    """JDBC inside the web class (FR-G4). The row mapping is pasted into both loaders (copy_paste smell)."""
    m, E, idv = e.meta, v["E"], v["idv"]
    mapping = ["//@@B smell type=copy_paste", f"                {E} rec = new {E}();"] + [
        f"                rec.set{cap(f)}(rs.{SQL_GET[t]}(\"{snake_up(f)}\"));"
        for f, t in fields_of(m, e.extra_fields)] + ["//@@E"]
    load = (["//@@B method name=loadRecord cc=3", f"    private {E} loadRecord(String {idv}) {{"] + jdbc_try(
        by_id_query(e, idv) + ["            if (rs.next()) {"] + mapping +
        ["                return rec;", "            }", "            return null;"]) + ["    }", "//@@E"])
    load_all = (["//@@B method name=loadAllRecords cc=3", f"    private List<{E}> loadAllRecords() {{",
                 f"        List<{E}> list = new ArrayList<{E}>();"] + jdbc_try(
        [f'            PreparedStatement ps = conn.prepareStatement("SELECT * FROM {m["table"]}");',
         "            ResultSet rs = ps.executeQuery();", "            while (rs.next()) {"] + mapping +
        ["                list.add(rec);", "            }"], SWALLOW if e.swallow_findall else None)
                + ["        return list;", "    }", "//@@E"])
    return [""] + load + [""] + load_all


def _web_imports(spec, e, extra: list) -> list:
    E, pkg = e.meta["name"], spec.package
    out = ["import java.io.IOException;", "import java.io.PrintWriter;"]
    if e.data_access == "web_jdbc":
        out += ["import java.sql.Connection;", "import java.sql.PreparedStatement;", "import java.sql.ResultSet;",
                "import java.sql.SQLException;"] + (["import java.sql.Statement;"] if e.sql_concat else []) + [
                   "import java.util.ArrayList;"]
    out += ["import java.util.List;", "import javax.servlet.http.HttpServletRequest;",
            "import javax.servlet.http.HttpServletResponse;", f"import {pkg}.dao.{E}Dao;", f"import {pkg}.model.{E};",
            f"import {pkg}.service.{E}Service;"]
    if e.data_access == "web_jdbc":
        out.append(f"import {pkg}.util.DbUtil;")
    return out + _sink_imports(spec, e) + [f"import {pkg}.util.LegacyHelper;"] + extra


SINK_CLASS = {"console": "ConsoleAuditSink", "file": "FileAuditSink"}


def _sink_imports(spec, e) -> list:
    if not e.audit_sink:
        return []
    return [f"import {spec.package}.util.AuditSink;", f"import {spec.package}.util.{SINK_CLASS[e.audit_sink]};"]


def _fields_block(e) -> list:
    E = e.meta["name"]
    out = [f"    private {E}Dao dao = new {E}Dao();", f"    private {E}Service service = new {E}Service();"]
    if e.audit_sink:
        out.append(f"    private AuditSink audit = new {SINK_CLASS[e.audit_sink]}();")
    return out


def render_servlet(spec, e, v) -> str:
    E, idv = v["E"], v["idv"]
    read, rcc = _read_branches(e, v, "return;")
    pre, pre_cc, post, post_cc = _write_branches(e, v, "return;")
    get = ([f"//@@B method name=doGet cc={2 + rcc}",
            "    protected void doGet(HttpServletRequest request, HttpServletResponse response) throws ServletException, IOException {",
            '        String op = request.getParameter("op");', '        response.setContentType("text/plain");',
            "        PrintWriter out = response.getWriter();"] + read +
           [f'        String {idv} = request.getParameter("id");'] + _load_or_404(e, v, False) +
           [f"        out.print({v['ev']}.toCsv());", "    }", "//@@E"])
    post_m = ([f"//@@B method name=doPost cc={3 + pre_cc + post_cc}",
               "    protected void doPost(HttpServletRequest request, HttpServletResponse response) throws ServletException, IOException {",
               '        response.setContentType("text/plain");', "        PrintWriter out = response.getWriter();",
               f'        String {idv} = request.getParameter("id");'] +
              (['        String op = request.getParameter("op");'] if pre or post else []) +
              [f"        if (LegacyHelper.isBlank({idv})) {{", '            out.print("MISSING_ID");', "            return;",
               "        }"] + pre + _load_or_404(e, v, False) + post + _operate(e, v) + ["    }", "//@@E"])
    out = ([f"package {spec.package}.web;", ""] +
           _web_imports(spec, e, ["import javax.servlet.ServletException;", "import javax.servlet.http.HttpServlet;"]) +
           ["", f"public class {E}Servlet extends HttpServlet {{", ""] + _fields_block(e) + [""] + get + [""] + post_m)
    if e.data_access == "web_jdbc":
        out += _web_jdbc_methods(e, v)
    return "\n".join(out + ["}"])


def render_struts(spec, e, v) -> str:
    E, idv = v["E"], v["idv"]
    read, rcc = _read_branches(e, v, "return null;")
    pre, pre_cc, post, post_cc = _write_branches(e, v, "return null;")
    execute = ([f"//@@B method name=execute cc={3 + rcc + pre_cc + post_cc}",
                "    public ActionForward execute(ActionMapping mapping, ActionForm form, HttpServletRequest request, HttpServletResponse response) throws Exception {",
                '        response.setContentType("text/plain");', "        PrintWriter out = response.getWriter();",
                '        String op = request.getParameter("op");'] + read +
               [f'        String {idv} = request.getParameter("id");', f"        if (LegacyHelper.isBlank({idv})) {{",
                '            out.print("MISSING_ID");', "            return null;", "        }"] + pre +
               _load_or_404(e, v, True) + post + _operate(e, v) + ["        return null;", "    }", "//@@E"])
    out = ([f"package {spec.package}.web;", ""] +
           _web_imports(spec, e, ["import org.apache.struts.action.Action;", "import org.apache.struts.action.ActionForm;",
                                  "import org.apache.struts.action.ActionForward;",
                                  "import org.apache.struts.action.ActionMapping;"]) +
           ["", f"public class {E}Action extends Action {{", ""] + _fields_block(e) + [""] + execute)
    if e.data_access == "web_jdbc":
        out += _web_jdbc_methods(e, v)
    return "\n".join(out + ["}"])


def _endpoint(name: str, cc: int, verb: str, path: str | None, sig: str, body: list) -> list:
    return ([f"//@@B method name={name} cc={cc}", f"    @{verb}"] + ([f'    @Path("{path}")'] if path else []) +
            ['    @Produces("text/plain")', f"    public String {sig} {{"] + body + ["    }", "//@@E"])


def render_jaxrs(spec, e, v) -> str:
    m, E, idv, ev, pv, rv = e.meta, v["E"], v["idv"], v["ev"], v["pv"], v["rv"]
    crud = e.crud
    pid = f'@PathParam("id") String {idv}'
    bind_params = (f'@QueryParam("{m["name_field"]}") String newName, @QueryParam("{m["num_field"]}") String newLimitRaw, '
                   f'@QueryParam("{m["level_field"]}") String newLevelRaw')

    def bind(target):
        return [f"        {target}.set{cap(m['name_field'])}(newName);",
                f"        {target}.set{cap(m['num_field'])}(LegacyHelper.parseAmount(newLimitRaw));",
                f"        {target}.set{cap(m['level_field'])}(LegacyHelper.parseLevel(newLevelRaw));"]

    not_found = [f"        {E} {ev} = dao.findById({idv});", f"        if ({ev} == null) {{",
                 '            return "NOT_FOUND";', "        }"]
    methods = [_endpoint("list", 2, "GET", None, "list()", _csv_loop(E, "dao.findAll()", "        ") +
                         ["        return sb.toString();"]),
               _endpoint("get", 2, "GET", "/{id}", f"get({pid})", not_found + [f"        return {ev}.toCsv();"])]
    if "countAll" in crud:
        methods.append(_endpoint("count", 1, "GET", "/count", "count()",
                                 ["        return String.valueOf(dao.countAll());"]))
    if "findByStatus" in crud:
        methods.append(_endpoint("byStatus", 2, "GET", "/by-status/{status}", 'byStatus(@PathParam("status") String wanted)',
                                 _csv_loop(E, "dao.findByStatus(wanted)", "        ") + ["        return sb.toString();"]))
    methods.append(_endpoint(m["op"], 2, "POST", f"/{{id}}/{m['op']}",
                             f'{m["op"]}({pid}, @QueryParam("{m["param"]}") String {pv}Raw)',
                             not_found + [f"        String {rv} = service.{m['op']}({ev}, LegacyHelper.parseAmount({pv}Raw));",
                                          f"        dao.logOperation({idv}, {rv});"] + _after_operation(e, v) + [
                                          f"        System.out.println(LegacyHelper.describe({rv}));",
                                          f"        return {rv};"]))
    if "insert" in crud:
        methods.append(_endpoint("create", 1, "POST", "/{id}/create", f"create({pid}, {bind_params})",
                                 [f"        {E} rec = new {E}();", f"        rec.set{cap(m['id_field'])}({idv});"] +
                                 bind("rec") + [f'        rec.set{cap(m["status_field"])}("ACTIVE");',
                                                "        dao.insert(rec);", '        return "CREATED";']))
    if "update" in crud:
        methods.append(_endpoint("update", 2, "PUT", "/{id}", f"update({pid}, {bind_params})",
                                 not_found + bind(ev) + [f"        dao.update({ev});", '        return "UPDATED";']))
    if "updateStatus" in crud:
        methods.append(_endpoint("setStatus", 1, "POST", "/{id}/status",
                                 f'setStatus({pid}, @QueryParam("{m["status_field"]}") String newStatus)',
                                 [f"        dao.updateStatus({idv}, newStatus);", '        return "UPDATED";']))
    if "deleteById" in crud:
        methods.append(_endpoint("delete", 2, "DELETE", "/{id}", f"delete({pid})",
                                 [f'        return dao.deleteById({idv}) > 0 ? "DELETED" : "NOT_FOUND";']))
    verbs = ["GET", "POST"] + (["PUT"] if "update" in crud else []) + (["DELETE"] if "deleteById" in crud else [])
    out = [f"package {spec.package}.web;", ""] + [f"import javax.ws.rs.{x};" for x in sorted(
        verbs + ["Path", "PathParam", "Produces", "QueryParam"])] + [
              f"import {spec.package}.dao.{E}Dao;", f"import {spec.package}.model.{E};",
              f"import {spec.package}.service.{E}Service;"] + _sink_imports(spec, e) + [
              f"import {spec.package}.util.LegacyHelper;", "",
              f'@Path("/{m["path"]}")', f"public class {E}Resource {{", ""] + _fields_block(e)
    for mt in methods:
        out += [""] + mt
    return "\n".join(out + ["}"])


def render_web(spec, e, nm: Namer):
    v = _web_vars(e, nm)
    if e.web_style == "servlet":
        return f"{v['E']}Servlet", render_servlet(spec, e, v)
    if e.web_style == "struts":
        return f"{v['E']}Action", render_struts(spec, e, v)
    return f"{v['E']}Resource", render_jaxrs(spec, e, v)


def render_helper(spec, rng):
    n = spec.describe_cases
    codes = ["OK", "NOT_FOUND", "MISSING_ID"] + [f"ERR_{i:02d}" for i in range(n - 3)]
    cases = []
    for c in codes:
        cases += [f'        case "{c}":', f'            text = "{c.replace("_", " ").lower()}";', "            break;"]
    describe = (["//@@B smell type=long_method", f"//@@B method name=describe cc={1 + n}",
                 "    public static String describe(String result) {", "        String text;",
                 "        String key = result;", '        int idx = result.indexOf(":");', "        if (idx > 0) {",
                 "            key = result.substring(idx + 1);", "        }", "        switch (key) {"] + cases +
                ["        default:", '            text = "unknown";', "        }",
                 '        return "[" + key + "] " + text;', "    }", "//@@E", "//@@E"])
    # describe has an extra `if` -> cc = 1 + n cases + 1 if
    describe[1] = f"//@@B method name=describe cc={2 + n}"
    # parseLevel is only called by create/update handlers; without them it is dead code
    parse_level = ["//@@B method name=parseLevel cc=3", "    public static int parseLevel(String raw) {",
                   "        try {", "            return Integer.parseInt(raw.trim());",
                   "        } catch (NumberFormatException e) {", "            return 0;",
                   "        } catch (NullPointerException e) {", "            return 0;", "        }", "    }", "//@@E", ""]
    if not spec.uses_level_parser:
        parse_level = ["//@@B dead kind=method symbol=LegacyHelper.parseLevel"] + parse_level[:-1] + ["//@@E", ""]
    # FR-G16: reflective call by method name; the callee has no static call site
    invoke = ["//@@B method name=invoke cc=2", "    public static Object invoke(Object target, String name, Object arg) {",
              "        try {", "            Method m = target.getClass().getMethod(name, arg.getClass());",
              "            return m.invoke(target, arg);", "        } catch (Exception e) {", "            return null;",
              "        }", "    }", "//@@E", ""] if spec.uses_reflection else []
    imports = (["import java.lang.reflect.Method;"] if spec.uses_reflection else []) + [
        "import java.sql.Timestamp;", "import java.util.Locale;"]
    out = [f"package {spec.package}.util;", ""] + imports + ["",
           "//@@B smell type=god_class", "public class LegacyHelper {", "",
           "//@@B method name=fmt cc=1", "    public static String fmt(double v) {",
           '        return String.format(Locale.US, "%.2f", v);', "    }", "//@@E", "",
           "//@@B method name=isBlank cc=2", "    public static boolean isBlank(String s) {",
           "        return s == null || s.trim().isEmpty();", "    }", "//@@E", "",
           "//@@B method name=safeEquals cc=2", "    public static boolean safeEquals(String a, String b) {",
           "        return a != null && a.equals(b);", "    }", "//@@E", "",
           "//@@B method name=parseAmount cc=2", "    public static double parseAmount(String raw) {",
           "        try {", "            return Double.parseDouble(raw);",
           "        } catch (NumberFormatException e) {", "            return -1;", "        } catch (NullPointerException e) {",
           "            return -1;", "        }", "    }", "//@@E", ""] + parse_level + [
           "//@@B method name=nowStamp cc=1", "    public static Timestamp nowStamp() {",
           "        return new Timestamp(System.currentTimeMillis());", "    }", "//@@E", ""] + invoke + describe + [""]
    # parseAmount has two catches -> cc 3
    out[out.index("//@@B method name=parseAmount cc=2")] = "//@@B method name=parseAmount cc=3"
    out += ["//@@B dead kind=method symbol=LegacyHelper.banner", "//@@B method name=banner cc=1",
            "    public static String banner(String title) {", '        return padLeft(title, 40) + "\\n";', "    }",
            "//@@E", "//@@E", "",
            "//@@B dead kind=method symbol=LegacyHelper.padLeft", "//@@B method name=padLeft cc=2",
            "    public static String padLeft(String s, int width) {", "        StringBuilder sb = new StringBuilder(s);",
            "        while (sb.length() < width) {", "            sb.insert(0, ' ');", "        }",
            "        return sb.toString();", "    }", "//@@E", "//@@E", "",
            "//@@B dead kind=method symbol=LegacyHelper.oldChecksum", "//@@B method name=oldChecksum cc=2",
            "    public static int oldChecksum(String s) {", "        int sum = 0;",
            "        for (char c : s.toCharArray()) {", "//@@B smell type=magic_number", "            sum = sum * 31 + c;",
            "//@@E", "        }",
            "        return sum;", "    }", "//@@E", "//@@E", "",
            "//@@B dead kind=method symbol=LegacyHelper.legacyDateFormat", "//@@B method name=legacyDateFormat cc=1",
            "    public static String legacyDateFormat() {", '        return "dd-MMM-yyyy";', "    }", "//@@E", "//@@E",
            "}", "//@@E"]
    return "\n".join(out)


def render_audit_sinks(spec) -> dict:
    """FR-G16: one interface, several implementations. Web classes hold the interface type, so a
    call graph has to resolve audit.record(..) to the implementations that are actually created.
    MailAuditSink is never instantiated, and an unused console/file sink is dead too."""
    used = {SINK_CLASS[k] for k in spec.sinks_used}
    if not used:
        return {}
    pkg = f"package {spec.package}.util;"

    def dead(name, lines):
        return [f"//@@B dead kind=class symbol={name}"] + lines + ["//@@E"] if name not in used else lines

    console = ["public class ConsoleAuditSink implements AuditSink {", "",
               "//@@B method name=record cc=1", "    public void record(String id, String result) {",
               '        System.out.println("AUDIT " + id + " " + result);', "    }", "//@@E", "}"]
    file_ = ["public class FileAuditSink implements AuditSink {", "",
             '    private String path = System.getProperty("audit.file", "audit.log");', "",
             "//@@B method name=record cc=2", "    public void record(String id, String result) {", "        try {",
             "            FileWriter w = new FileWriter(path, true);", '            w.write(id + "," + result + "\\n");',
             "            w.close();", "//@@B smell type=swallowed_exception", "        } catch (IOException e) {",
             "            e.printStackTrace();", "//@@E", "        }", "    }", "//@@E", "}"]
    mail = ["//@@B dead kind=class symbol=MailAuditSink", "public class MailAuditSink implements AuditSink {", "",
            "    private StringBuilder outbox = new StringBuilder();", "",
            "//@@B method name=record cc=1", "    public void record(String id, String result) {",
            "        outbox.append(id).append(' ').append(result).append('\\n');", "    }", "//@@E", "",
            "//@@B method name=pending cc=1", "    public String pending() {", "        return outbox.toString();",
            "    }", "//@@E", "}", "//@@E"]
    return {
        "AuditSink": "\n".join([pkg, "", "public interface AuditSink {", "",
                                "    void record(String id, String result);", "}"]),
        "ConsoleAuditSink": "\n".join([pkg, ""] + dead("ConsoleAuditSink", console)),
        "FileAuditSink": "\n".join([pkg, "", "import java.io.FileWriter;", "import java.io.IOException;", ""] +
                                   dead("FileAuditSink", file_)),
        "MailAuditSink": "\n".join([pkg, ""] + mail),
    }


def render_dbutil(spec):
    return "\n".join([
        f"package {spec.package}.util;", "", "import java.sql.Connection;", "import java.sql.DriverManager;",
        "import java.sql.SQLException;", "", "public class DbUtil {", "",
        "//@@B method name=getConnection cc=1", "    public static Connection getConnection() throws SQLException {",
        '        String url = System.getProperty("db.url", "jdbc:mysql://localhost/legacy");',
        '        return DriverManager.getConnection(url, System.getProperty("db.user", "app"), System.getProperty("db.pass", ""));',
        "    }", "//@@E", "",
        "//@@B method name=close cc=3", "    public static void close(Connection c) {", "        if (c != null) {",
        "            try {", "                c.close();", "//@@B smell type=swallowed_exception",
        "            } catch (SQLException ignored) {", "//@@E", "            }", "        }", "    }", "//@@E", "}"])


def render_orphan(spec):
    D = cap(spec.domain)
    name = f"Old{D}ReportGenerator"
    return name, "\n".join([
        f"package {spec.package}.util;", "", "import java.util.List;", "",
        f"//@@B dead kind=class symbol={name}", f"public class {name} {{", "",
        f"//@@B method name=generate cc=2 dead=1", "    public String generate(List<String> rows) {",
        "        StringBuilder sb = new StringBuilder(header());", "        for (String r : rows) {",
        '            sb.append(r).append("\\n");', "        }", "        sb.append(footer());",
        "        return sb.toString();", "    }", "//@@E", "",
        "//@@B method name=header cc=1 dead=1", "    private String header() {",
        f'        return "{D.upper()} DAILY REPORT\\n";', "    }", "//@@E", "",
        "//@@B method name=footer cc=1 dead=1", "    private String footer() {", '        return "-- end --\\n";',
        "    }", "//@@E", "}", "//@@E"])


def render_test(spec, e):
    m, E = e.meta, e.meta["name"]
    out = [f"package {spec.package}.service;", "", "import static org.junit.Assert.assertEquals;", "",
           "import org.junit.Test;", f"import {spec.package}.model.{E};", "",
           f"public class {E}ServiceCharacterizationTest {{", "",
           f"    private {E} make(double num, int level, String status) {{", f"        {E} e = new {E}();",
           f'        e.set{cap(m["id_field"])}("T-1");', f'        e.set{cap(m["name_field"])}("Test");',
           f"        e.set{cap(m['num_field'])}(num);", f"        e.set{cap(m['level_field'])}(level);",
           f"        e.set{cap(m['status_field'])}(status);", "        return e;", "    }"]
    for i, c in enumerate(characterization_cases(e), 1):
        out += ["", f"    // {c['why']}", "    @Test", f"    public void case{i:02d}() {{",
                f'        assertEquals("{c["expected"]}", new {E}Service().{m["op"]}(make({c["num"]}, {c["level"]}, "{c["status"]}"), {c["param"]}));',
                "    }"]
    out.append("}")
    return "\n".join(out)


def render_pom(spec):
    deps = "\n".join(f"""        <dependency>
            <groupId>{d['groupId']}</groupId>
            <artifactId>{d['artifactId']}</artifactId>
            <version>{d['version']}</version>
        </dependency>""" for d in spec.deps)
    jaxrs = any(e.web_style == "jaxrs" for e in spec.entities)
    jaxrs_dep = """
        <dependency>
            <groupId>javax.ws.rs</groupId>
            <artifactId>javax.ws.rs-api</artifactId>
            <version>2.0.1</version>
            <scope>provided</scope>
        </dependency>""" if jaxrs else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
         xsi:schemaLocation="http://maven.apache.org/POM/4.0.0 http://maven.apache.org/xsd/maven-4.0.0.xsd">
    <modelVersion>4.0.0</modelVersion>
    <groupId>com.{spec.company}</groupId>
    <artifactId>{spec.domain}-legacy</artifactId>
    <version>1.0-SNAPSHOT</version>
    <packaging>war</packaging>

    <properties>
        <maven.compiler.source>1.8</maven.compiler.source>
        <maven.compiler.target>1.8</maven.compiler.target>
        <project.build.sourceEncoding>UTF-8</project.build.sourceEncoding>
        <failOnMissingWebXml>false</failOnMissingWebXml>
    </properties>

    <dependencies>
        <dependency>
            <groupId>javax.servlet</groupId>
            <artifactId>javax.servlet-api</artifactId>
            <version>3.0.1</version>
            <scope>provided</scope>
        </dependency>{jaxrs_dep}
{deps}
        <dependency>
            <groupId>junit</groupId>
            <artifactId>junit</artifactId>
            <version>4.13.2</version>
            <scope>test</scope>
        </dependency>
    </dependencies>
</project>
"""


def render_webxml(spec):
    parts = []
    for e in spec.entities:
        E, path = e.meta["name"], e.meta["path"]
        if e.web_style == "servlet":
            parts.append(f"""    <servlet>
        <servlet-name>{E}Servlet</servlet-name>
        <servlet-class>{spec.package}.web.{E}Servlet</servlet-class>
    </servlet>
    <servlet-mapping>
        <servlet-name>{E}Servlet</servlet-name>
        <url-pattern>/{path}</url-pattern>
    </servlet-mapping>""")
    if any(e.web_style == "struts" for e in spec.entities):
        parts.append("""    <servlet>
        <servlet-name>action</servlet-name>
        <servlet-class>org.apache.struts.action.ActionServlet</servlet-class>
        <init-param>
            <param-name>config</param-name>
            <param-value>/WEB-INF/struts-config.xml</param-value>
        </init-param>
    </servlet>
    <servlet-mapping>
        <servlet-name>action</servlet-name>
        <url-pattern>*.do</url-pattern>
    </servlet-mapping>""")
    if any(e.web_style == "jaxrs" for e in spec.entities):
        parts.append(f"""    <servlet>
        <servlet-name>jersey</servlet-name>
        <servlet-class>com.sun.jersey.spi.container.servlet.ServletContainer</servlet-class>
        <init-param>
            <param-name>com.sun.jersey.config.property.packages</param-name>
            <param-value>{spec.package}.web</param-value>
        </init-param>
    </servlet>
    <servlet-mapping>
        <servlet-name>jersey</servlet-name>
        <url-pattern>/api/*</url-pattern>
    </servlet-mapping>""")
    body = "\n".join(parts)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<web-app xmlns="http://java.sun.com/xml/ns/javaee" version="3.0">
    <display-name>{spec.domain}-legacy</display-name>
{body}
</web-app>
"""


def render_struts_config(spec):
    acts = "\n".join(
        f'        <action path="/{e.meta["path"]}" type="{spec.package}.web.{e.meta["name"]}Action" scope="request"/>'
        for e in spec.entities if e.web_style == "struts")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE struts-config PUBLIC "-//Apache Software Foundation//DTD Struts Configuration 1.3//EN"
    "http://struts.apache.org/dtds/struts-config_1_3.dtd">
<struts-config>
    <action-mappings>
{acts}
    </action-mappings>
</struts-config>
"""


def render_schema(spec):
    out = []
    for e in spec.entities:
        m = e.meta
        cols = []
        for f, t in fields_of(m, e.extra_fields):
            sqlt = {"String": "VARCHAR(64)", "double": "DECIMAL(15,2)", "int": "INT"}[t]
            cols.append(f"    {snake_up(f)} {sqlt}" + (" PRIMARY KEY" if f == m["id_field"] else ""))
        out.append(f"CREATE TABLE {m['table']} (\n" + ",\n".join(cols) + "\n);")
    out.append("CREATE TABLE AUDIT_LOG (\n    REF_ID VARCHAR(64),\n    RESULT VARCHAR(128),\n    CREATED_AT TIMESTAMP\n);")
    return "\n\n".join(out) + "\n"


# ----------------------------------------------------------------------------
# main entry
# ----------------------------------------------------------------------------
def rule_statement(e: EntitySpec, r: RuleSpec, inline: bool):
    m = e.meta
    P, E = m["param"], m["name"]
    if r.shape == "min":
        return f"{E}.{m['op']}: {P} must be positive", f"{P} <= 0 -> REJECT"
    if r.shape == "status":
        return f"{E}.{m['op']}: blocked records cannot {m['op']}", f"{m['status_field']} == 'BLOCKED' -> REJECT"
    if r.shape == "gt_field":
        return f"{E}.{m['op']}: {P} cannot exceed the record's {m['num_field']}", f"{P} > {m['num_field']} -> REJECT"
    if r.shape == "combo":
        L, K = r.params["limit"], r.params["min_level"]
        return (f"{E}.{m['op']}: {P} above {L} needs {m['level_field']} of at least {K}",
                f"{P} > {L} and {m['level_field']} < {K} -> REJECT")
    t, rate, flat = r.params["threshold"], r.params["rate"], r.params["flat"]
    return (f"{E}.{m['op']}: {m['tier_label']} is {rate * 100:g}% of {P} above {t}, otherwise a flat {flat}",
            f"{m['tier_label']} = {P} * {rate} if {P} > {t} else {flat}")


def class_span(text: str) -> tuple[int, int]:
    """1-based span of the top-level class, annotations included (as tree-sitter reports it)."""
    lines = text.split("\n")
    i = next(k for k, ln in enumerate(lines) if ln.startswith(("public class ", "public interface ")))
    while i > 0 and lines[i - 1].startswith("@"):
        i -= 1
    j = max(k for k, ln in enumerate(lines) if ln.rstrip() == "}")
    return i + 1, j + 1


def threshold_smells(rel: str, cls: str, text: str, anns: list) -> list:
    """long_method / god_class smells implied by the size of what the templates emitted (see docstring)."""
    out = []
    explicit = {}
    for a in anns:
        if a["kind"] == "smell":
            explicit.setdefault(a["attrs"]["type"], []).append((a["start"], a["end"]))
    methods = [a for a in anns if a["kind"] == "method"]
    for a in methods:
        if a["end"] - a["start"] + 1 > LONG_METHOD_LINES and not any(
                s <= a["end"] and a["start"] <= e for s, e in explicit.get("long_method", [])):
            out.append({"type": "long_method", "class": cls, "file": rel, "start_line": a["start"],
                        "end_line": a["end"]})
    start, end = class_span(text)
    is_data_class = "/model/" in rel
    if not is_data_class and "god_class" not in explicit and (
            len(methods) >= GOD_CLASS_METHODS or end - start > GOD_CLASS_LINES):
        out.append({"type": "god_class", "class": cls, "file": rel, "start_line": start, "end_line": end})
    return out


def project_name(spec: ProjectSpec) -> str:
    name = f"{spec.domain}-legacy-{spec.seed}"
    if spec.size != DEFAULT_SIZE:
        name += f"-{spec.size}"
    if spec.difficulty != DEFAULT_DIFFICULTY:
        name += f"-{spec.difficulty}"
    return name


def feature_counts(spec: ProjectSpec) -> dict:
    rules = [r for e in spec.entities for r in e.rules]
    return {"nested_if": sum(r.form == "nested" for r in rules),
            "split_rule": sum(r.form == "split" for r in rules),
            "audit_sink": sum(bool(e.audit_sink) for e in spec.entities),
            "reflection": sum(bool(e.trail_call) for e in spec.entities),
            "computed_name": sum(e.trail_call == "computed" for e in spec.entities)}


def generate(seed: int, out_root: str | Path, domain: str | None = None,
             size: str = DEFAULT_SIZE, difficulty: str = DEFAULT_DIFFICULTY) -> tuple[Path, dict]:
    spec = build_spec(seed, domain, size, difficulty)
    rng = random.Random(seed * 7919 + 1)
    nm = Namer(spec.naming)
    proj = Path(out_root) / project_name(spec)
    if proj.exists():
        shutil.rmtree(proj)
    pkg_dir = Path("src/main/java") / spec.package.replace(".", "/")
    test_dir = Path("src/test/java") / spec.package.replace(".", "/")

    files: dict[str, str] = {}  # rel path -> raw (marked) text
    for e in spec.entities:
        E = e.meta["name"]
        files[str(pkg_dir / "model" / f"{E}.java")] = render_model(spec, e)
        files[str(pkg_dir / "service" / f"{E}Service.java")] = render_service(spec, e, nm)
        files[str(pkg_dir / "dao" / f"{E}Dao.java")] = render_dao(spec, e, nm)
        cls, src = render_web(spec, e, nm)
        files[str(pkg_dir / "web" / f"{cls}.java")] = src
        files[str(test_dir / "service" / f"{E}ServiceCharacterizationTest.java")] = render_test(spec, e)
    files[str(pkg_dir / "util" / "LegacyHelper.java")] = render_helper(spec, rng)
    files[str(pkg_dir / "util" / "DbUtil.java")] = render_dbutil(spec)
    oname, osrc = render_orphan(spec)
    files[str(pkg_dir / "util" / f"{oname}.java")] = osrc
    for sname, ssrc in render_audit_sinks(spec).items():
        files[str(pkg_dir / "util" / f"{sname}.java")] = ssrc
    files["pom.xml"] = render_pom(spec)
    files["src/main/webapp/WEB-INF/web.xml"] = render_webxml(spec)
    if any(e.web_style == "struts" for e in spec.entities):
        files["src/main/webapp/WEB-INF/struts-config.xml"] = render_struts_config(spec)
    files["src/main/resources/schema.sql"] = render_schema(spec)

    gt = {"meta": {}, "methods": [], "dead_code": [], "dependencies": [], "business_rules": [],
          "smells": [], "characterization_tests": []}
    total_loc = 0
    rule_specs = {r.id: (e, r) for e in spec.entities for r in e.rules}
    predicates = {}  # rule id -> predicate method location (split rules)
    for rel, raw in files.items():
        rel = Path(rel).as_posix()
        text, anns = finalize(raw)
        p = proj / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        if not rel.endswith(".java"):
            continue
        cls = Path(rel).stem
        if rel.startswith("src/main"):
            total_loc += sum(1 for ln in text.splitlines() if ln.strip())
            gt["smells"] += threshold_smells(rel, cls, text, anns)
        for a in anns:
            k, at = a["kind"], a["attrs"]
            loc = {"file": rel, "start_line": a["start"], "end_line": a["end"]}
            if k == "method":
                gt["methods"].append({"class": cls, "method": at["name"], "cyclomatic_complexity": int(at["cc"]),
                                      "dead": at.get("dead") == "1", **loc})
            elif k == "dead":
                gt["dead_code"].append({"kind": at["kind"], "symbol": at["symbol"], **loc})
            elif k == "smell":
                gt["smells"].append({"type": at["type"], "class": cls, **loc})
            elif k == "rule":
                e, r = rule_specs[at["id"]]
                stmt, formal = rule_statement(e, r, spec.inline_constants)
                gt["business_rules"].append({"id": r.id, "entity": e.meta["name"], "operation": e.meta["op"],
                                             "shape": r.shape, "form": r.form, "statement": stmt, "formal": formal,
                                             "outcome": rule_outcome(e, r), "params": r.params, **loc})
            elif k == "pred":
                predicates[at["id"]] = {"method": PREDICATES[rule_specs[at["id"]][1].shape], **loc}
    for br in gt["business_rules"]:
        if br["id"] in predicates:
            br["predicate"] = predicates[br["id"]]
    # mark methods of dead classes / dead methods
    dead_syms = {d["symbol"] for d in gt["dead_code"]}
    for mth in gt["methods"]:
        if f"{mth['class']}.{mth['method']}" in dead_syms or mth["class"] in dead_syms:
            mth["dead"] = True
    for d in spec.deps:
        gt["dependencies"].append({"groupId": d["groupId"], "artifactId": d["artifactId"], "version": d["version"],
                                   "cves": [{"id": c, "severity": s} for c, s in d["cves"]]})
    for e in spec.entities:
        for c in characterization_cases(e):
            gt["characterization_tests"].append({"entity": e.meta["name"], "operation": e.meta["op"],
                                                 "service": f"{e.meta['name']}Service", **c})
    # FR-G11: golden-master HTTP cases (separate RNG; other files are unaffected)
    from codebridge.generator.golden import CASES_FILE, SEED_FILE, golden_master
    seed_sql, gm_cases, gt["golden_master"] = golden_master(spec)
    (proj / SEED_FILE).parent.mkdir(parents=True, exist_ok=True)
    (proj / SEED_FILE).write_text(seed_sql)
    (proj / CASES_FILE).write_text(json.dumps(gm_cases, indent=2))
    gt["meta"] = {"seed": seed, "generator_version": GENERATOR_VERSION, "domain": spec.domain,
                  "package": spec.package, "naming_style": spec.naming,
                  "constants_style": "inline" if spec.inline_constants else "named",
                  "size": spec.size, "difficulty": spec.difficulty, "features": feature_counts(spec),
                  "entities": [{"name": e.meta["name"], "web_style": e.web_style, "path": e.meta["path"],
                                "operation": e.meta["op"], "param": e.meta["param"],
                                "data_access": e.data_access, "crud": list(e.crud),
                                "audit_sink": e.audit_sink, "trail_call": e.trail_call} for e in spec.entities],
                  "loc_main": total_loc, "files": len(files)}
    (proj / "ground_truth.json").write_text(json.dumps(gt, indent=2))
    return proj, gt


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Generate a legacy Java EE project with ground truth")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--domain", choices=sorted(DOMAINS))
    ap.add_argument("--size", choices=list(SIZES), default=DEFAULT_SIZE)
    ap.add_argument("--difficulty", choices=list(DIFFICULTIES), default=DEFAULT_DIFFICULTY)
    ap.add_argument("--out", default="workspace/generated")
    a = ap.parse_args()
    path, g = generate(a.seed, a.out, a.domain, a.size, a.difficulty)
    print(f"wrote {path}  LOC={g['meta']['loc_main']}  methods={len(g['methods'])}  "
          f"dead={len(g['dead_code'])}  rules={len(g['business_rules'])}  smells={len(g['smells'])}")
