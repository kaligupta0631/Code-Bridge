"""Golden-master HTTP cases (FR-G11).

For every generated project: a seeded database state (`golden_master/seed.sql`) and an ordered list of
HTTP requests with the response the legacy app must give (`golden_master/cases.json`). Expected
responses come from the generator's reference model, the same one that writes the characterization
tests, extended with a small model of the tables. Recording the cases on the running legacy app
(codebridge.sandbox) checks these predictions; replaying them on the migrated app measures behaviour
preservation (FR-V5).

The cases are replayed in order against one seeded database. Reads and operations come first, so
they all see the seed state; writes come last, each on a row of its own, and are followed by reads
that show their effect.

Values are drawn from a separate RNG, so adding golden masters left every other generated file as it was.
"""
from __future__ import annotations

import random
import re

from codebridge.generator.generate import (EntitySpec, ProjectSpec, characterization_cases, fields_of,
                                           reference_eval, snake_up)

GOLDEN_DIR = "golden_master"
CASES_FILE = f"{GOLDEN_DIR}/cases.json"
SEED_FILE = f"{GOLDEN_DIR}/seed.sql"
FORMAT_VERSION = 1
NAMES = ["Rao", "Iyer", "Khan", "Mehta", "Das", "Patel", "Nair", "Bose", "Shah", "Gill", "Menon", "Sethi"]
TAGS = ["OPS", "WEB", "BATCH", "SYS-A", "NORTH", "Q3"]
FILLER_DOUBLES = [0.5, 12.25, 99.75, 100.0, 1024.5]
WRITE_AMOUNTS = [500.0, 750.5, 2000.0, 3250.75, 9999.5]
MISSING_ID = "ZZ-404"


# ----------------------------------------------------------------------------
# Java semantics the expected responses depend on
# ----------------------------------------------------------------------------
def java_double(x: float) -> str:
    """Double.toString for the values used here: 0 or |x| in [0.001, 1e7) with at most two decimals.
    In that range Java and Python's repr() print the same shortest form ("1500.0", "12.25", "-1.0")."""
    x = float(x)
    if x == 0:
        return "0.0"
    if not 1e-3 <= abs(x) < 1e7 or round(x, 2) != x:
        raise ValueError(f"value outside the range the cases use: {x!r}")
    return repr(x)


def parse_amount(raw: str | None) -> float:
    """LegacyHelper.parseAmount: Double.parseDouble, -1 when missing or not a number."""
    try:
        return float(raw) if raw is not None else -1.0
    except ValueError:
        return -1.0


def parse_level(raw: str | None) -> int:
    """LegacyHelper.parseLevel: Integer.parseInt(raw.trim()), 0 when missing or not a number."""
    if raw is None or not re.fullmatch(r"\s*-?\d+\s*", raw):
        return 0
    return int(raw)


def csv_row(e: EntitySpec, row: dict) -> str:
    """Model.toCsv(): fields joined by commas; NULL reads back as null / 0 / 0.0."""
    out = []
    for f, t in fields_of(e.meta, e.extra_fields):
        v = row.get(f)
        if t == "String":
            out.append("null" if v is None else str(v))
        elif t == "int":
            out.append(str(v or 0))
        else:
            out.append(java_double(v or 0.0))
    return ",".join(out)


def sql_literal(v, t: str) -> str:
    if v is None:
        return "NULL"
    if t == "String":
        return "'" + str(v).replace("'", "''") + "'"
    if t == "double":
        return f"{v:.2f}"
    return str(v)


# ----------------------------------------------------------------------------
# requests per web style
# ----------------------------------------------------------------------------
class Api:
    """Builds the legacy request for each endpoint of one entity's web class."""

    def __init__(self, e: EntitySpec):
        self.e, self.m, self.style = e, e.meta, e.web_style
        self.base = {"servlet": f"/{self.m['path']}", "struts": f"/{self.m['path']}.do",
                     "jaxrs": f"/api/{self.m['path']}"}[self.style]
        self.form = self.style != "jaxrs"   # servlet and Struts take everything as request parameters

    def _req(self, method, path, query, endpoint):
        return {"method": method, "path": path, "query": {k: v for k, v in query.items() if v is not None}}, \
               f"{self.m['name']} {endpoint}"

    def list(self):
        if self.form:
            return self._req("GET", self.base, {"op": "list"}, "GET op=list")
        return self._req("GET", self.base, {}, "GET /")

    def count(self):
        if self.form:
            return self._req("GET", self.base, {"op": "count"}, "GET op=count")
        return self._req("GET", f"{self.base}/count", {}, "GET /count")

    def by_status(self, status):
        if self.form:
            return self._req("GET", self.base, {"op": "status", self.m["status_field"]: status}, "GET op=status")
        return self._req("GET", f"{self.base}/by-status/{status}", {}, "GET /by-status/{status}")

    @property
    def has_get(self) -> bool:
        return self.style != "struts"   # a Struts request with an id and no op runs the operation

    def get(self, rid):
        if self.form:
            return self._req("GET", self.base, {"id": rid}, "GET id=")
        return self._req("GET", f"{self.base}/{rid}", {}, "GET /{id}")

    def missing_id(self):
        return self._req("POST", self.base, {}, "POST without id")

    def operate(self, rid, amount):
        p = self.m["param"]
        if self.form:
            return self._req("POST", self.base, {"id": rid, p: amount}, f"POST {self.m['op']}")
        return self._req("POST", f"{self.base}/{rid}/{self.m['op']}", {p: amount}, f"POST /{{id}}/{self.m['op']}")

    def _fields(self, name, num, level):
        m = self.m
        return {m["name_field"]: name, m["num_field"]: num, m["level_field"]: level}

    def create(self, rid, name, num, level):
        if self.form:
            return self._req("POST", self.base, {"op": "create", "id": rid, **self._fields(name, num, level)},
                             "POST op=create")
        return self._req("POST", f"{self.base}/{rid}/create", self._fields(name, num, level), "POST /{id}/create")

    def update(self, rid, name, num, level):
        if self.form:
            return self._req("POST", self.base, {"op": "update", "id": rid, **self._fields(name, num, level)},
                             "POST op=update")
        return self._req("PUT", f"{self.base}/{rid}", self._fields(name, num, level), "PUT /{id}")

    def set_status(self, rid, status):
        sf = self.m["status_field"]
        if self.form:
            return self._req("POST", self.base, {"op": "setStatus", "id": rid, sf: status}, "POST op=setStatus")
        return self._req("POST", f"{self.base}/{rid}/status", {sf: status}, "POST /{id}/status")

    def delete(self, rid):
        if self.form:
            return self._req("POST", self.base, {"op": "delete", "id": rid}, "POST op=delete")
        return self._req("DELETE", f"{self.base}/{rid}", {}, "DELETE /{id}")


def endpoints(e: EntitySpec) -> list[str]:
    """Every endpoint of the entity's legacy web class, in the labels the cases use."""
    api, crud = Api(e), e.crud
    calls = [api.list()] + ([api.count()] if "countAll" in crud else []) + \
            ([api.by_status("X")] if "findByStatus" in crud else []) + ([api.get("x")] if api.has_get else []) + \
            ([api.missing_id()] if api.form else []) + [api.operate("x", "1")] + \
            ([api.create("x", "n", "1", "1")] if "insert" in crud else []) + \
            ([api.update("x", "n", "1", "1")] if "update" in crud else []) + \
            ([api.set_status("x", "X")] if "updateStatus" in crud else []) + \
            ([api.delete("x")] if "deleteById" in crud else [])
    return [label for _, label in calls]


# ----------------------------------------------------------------------------
# seed rows and cases
# ----------------------------------------------------------------------------
def _filler(t: str, rng: random.Random):
    if rng.random() < 0.3:
        return None
    if t == "String":
        return rng.choice(TAGS)
    if t == "int":
        return rng.randint(0, 99)
    return rng.choice(FILLER_DOUBLES)


class Table:
    """The entity's table as the cases change it, in insertion order (H2's scan order)."""

    def __init__(self, e: EntitySpec, rng: random.Random):
        self.e, self.m, self.rng, self.rows = e, e.meta, rng, {}
        self.abbr = re.sub("[^A-Z]", "", e.meta["name"].upper())[:3]

    def add(self, num, level, status, fillers=True) -> str:
        rid = f"{self.abbr}-{101 + len(self.rows)}"
        m = self.m
        row = {m["id_field"]: rid, m["name_field"]: self.rng.choice(NAMES), m["num_field"]: num,
               m["level_field"]: level, m["status_field"]: status}
        for f, t in self.e.extra_fields:
            row[f] = _filler(t, self.rng) if fillers else None
        self.rows[rid] = row
        return rid

    def inserts(self) -> list[str]:
        fl = fields_of(self.m, self.e.extra_fields)
        cols = ", ".join(snake_up(f) for f, _ in fl)
        return [f"INSERT INTO {self.m['table']} ({cols}) VALUES ("
                + ", ".join(sql_literal(r.get(f), t) for f, t in fl) + ");" for r in self.rows.values()]


def entity_cases(e: EntitySpec, rng: random.Random) -> tuple[list[str], list[dict]]:
    m, crud, api = e.meta, e.crud, Api(e)
    num_f, lvl_f, st_f, name_f = m["num_field"], m["level_field"], m["status_field"], m["name_field"]
    t = Table(e, rng)

    # rows in the states the characterization cases need, plus one PENDING row and one row per write
    base = (1_000_000.0, 5, "ACTIVE")
    states = [base]
    for c in characterization_cases(e):
        st = (c["num"], c["level"], c["status"])
        if st not in states:
            states.append(st)
    row_of = {st: t.add(*st) for st in states}
    t.add(rng.choice([250.0, 1250.5, 4800.25]), rng.randint(1, 9), "PENDING")
    write_row = {op: t.add(rng.choice(WRITE_AMOUNTS), rng.randint(1, 9), "ACTIVE")
                 for op in ("update", "updateStatus", "deleteById") if op in crud}
    seed = t.inserts()

    cases = []

    def add(kind, why, call, body):
        req, label = call
        cases.append({"kind": kind, "why": why, "endpoint": label, "request": req,
                      "expected": {"status": 200, "body": body}})

    def listing(rows):
        return "".join(csv_row(e, r) + "\n" for r in rows)

    def get_body(rid):
        return csv_row(e, t.rows[rid]) if rid in t.rows else "NOT_FOUND"

    def operate(why, rid, raw):
        r = t.rows.get(rid)
        body = "NOT_FOUND" if r is None else reference_eval(e, r[num_f], r[lvl_f], r[st_f], parse_amount(raw))
        add("operation", why, api.operate(rid, raw), body)

    def reads(why_suffix):
        add("read", f"list all records{why_suffix}", api.list(), listing(t.rows.values()))
        if "countAll" in crud:
            add("read", f"count records{why_suffix}", api.count(), str(len(t.rows)))

    # 1) reads on the seed state
    reads("")
    if "findByStatus" in crud:
        for s in ("ACTIVE", "PENDING", "CLOSED"):
            add("read", f"records with status {s}", api.by_status(s),
                listing(r for r in t.rows.values() if r[st_f] == s))
    if api.has_get:
        add("read", "existing record", api.get(row_of[base]), get_body(row_of[base]))
        add("read", "unknown id", api.get(MISSING_ID), "NOT_FOUND")
    if api.form:
        add("read", "write without an id", api.missing_id(), "MISSING_ID")

    # 2) the operation: every characterization input, bad input, unknown record
    for c in characterization_cases(e):
        operate(c["why"], row_of[(c["num"], c["level"], c["status"])], repr(c["param"]))
    operate("amount missing", row_of[base], None)
    operate("amount not a number", row_of[base], "abc")
    operate("unknown record", MISSING_ID, "100.0")

    # 3) writes, each on its own row, followed by reads that show the effect
    if "insert" in crud:
        new_rows = [(f"{t.abbr}-NEW1", rng.choice(NAMES) + "Jr", "2500.5", "3"),
                    (f"{t.abbr}-NEW2", rng.choice(NAMES) + "Sr", "abc", None)]
        for rid, name, num, level in new_rows:
            add("write", "create a record" + (" with bad numbers" if num == "abc" else ""),
                api.create(rid, name, num, level), "CREATED")
            t.rows[rid] = {m["id_field"]: rid, name_f: name, num_f: parse_amount(num), lvl_f: parse_level(level),
                           st_f: "ACTIVE"}
            if api.has_get:
                add("read", "read the created record", api.get(rid), get_body(rid))
        operate("operation on a created record", new_rows[0][0], "100.0")
    if "update" in crud:
        rid = write_row["update"]
        name, num, level = rng.choice(NAMES) + "Upd", "4321.75", "7"
        add("write", "update a record", api.update(rid, name, num, level), "UPDATED")
        t.rows[rid].update({name_f: name, num_f: parse_amount(num), lvl_f: parse_level(level)})
        if api.has_get:
            add("read", "read the updated record", api.get(rid), get_body(rid))
        add("write", "update an unknown record", api.update(MISSING_ID, "Nobody", "1.0", "1"), "NOT_FOUND")
    if "updateStatus" in crud:
        rid = write_row["updateStatus"]
        add("write", "block a record", api.set_status(rid, "BLOCKED"), "UPDATED")
        t.rows[rid][st_f] = "BLOCKED"
        if api.has_get:
            add("read", "read the blocked record", api.get(rid), get_body(rid))
        operate("operation on the blocked record", rid, "100.0")
        add("write", "status of an unknown record (no existence check)", api.set_status(MISSING_ID, "BLOCKED"),
            "UPDATED")
    if "deleteById" in crud:
        rid = write_row["deleteById"]
        add("write", "delete a record", api.delete(rid), "DELETED")
        del t.rows[rid]
        add("write", "delete it again", api.delete(rid), "NOT_FOUND")
        if api.has_get:
            add("read", "read the deleted record", api.get(rid), "NOT_FOUND")
    if any(op in crud for op in ("insert", "update", "updateStatus", "deleteById")):
        reads(" after the writes")
    return seed, cases


def golden_master(spec: ProjectSpec) -> tuple[str, dict, dict]:
    """Returns (seed.sql text, cases.json content, ground-truth summary)."""
    rng = random.Random(spec.seed * 1_000_003 + 0x601D)
    seed, cases = [], []
    for e in spec.entities:
        s, c = entity_cases(e, rng)
        seed += [f"-- {e.meta['name']}"] + s + [""]
        for i, case in enumerate(c, 1):
            cases.append({"id": f"{e.meta['path']}-{i:02d}", "entity": e.meta["name"], "style": e.web_style, **case})
    covered = {c["endpoint"] for c in cases}
    all_eps = [ep for e in spec.entities for ep in endpoints(e)]
    kinds = {}
    for c in cases:
        kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
    doc = {"format": FORMAT_VERSION, "seed_sql": SEED_FILE, "ordered": True,
           "note": "Replay in order on a database loaded with schema.sql then seed.sql. Compare status and body.",
           "cases": cases}
    summary = {"dir": GOLDEN_DIR, "cases": len(cases), "by_kind": kinds,
               "seed_rows": sum(1 for ln in seed if ln.startswith("INSERT")),
               "endpoints": len(all_eps), "endpoints_covered": sum(ep in covered for ep in all_eps)}
    return "\n".join(seed), doc, summary
