"""Call-graph recall against the compiler (FR-A11).

The reference is what javac wrote into the class files: `javap -c -p -v` lists every call instruction with
the class and method it names. Both graphs are reduced to Class.method nodes of the project's own code:
  - a call inside an anonymous class or a lambda belongs to the method around it, as in the source;
  - a call naming an inherited method belongs to the class that declares it;
  - calls the compiler adds (super() in a constructor, enum helpers, accessors) are left out.
Recall is the share of the compiler's calls that the analyzer's graph has. Precision is reported as well,
but the graph links an unresolved receiver to every method of that name on purpose (no false dead code).
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from ..analysis.analyzers import build_call_graph
from ..analysis.javaparse import ProjectModel

_CLASS = re.compile(r"^\s+this_class: #\d+\s+// (\S+)")
_SUPER = re.compile(r"^\s+super_class: #\d+\s+// (\S+)")
_METHOD = re.compile(r"^  (?:[\w.$<>\[\],? @]+ )?([\w.$]+)\(.*\).*;$")
_CLINIT = re.compile(r"^  static \{\};$")
_CALL = re.compile(r"^\s+\d+: invoke(?:virtual|special|static|interface)\s.*// (?:Interface)?Method (\S+?):\(")
_FLAGS = re.compile(r"^    flags: .*\bACC_(?:SYNTHETIC|BRIDGE)\b")
_ENCLOSING = re.compile(r"^EnclosingMethod: #\S+\s+// (\S+)")


def _simple(jvm_class: str) -> str:
    """com/acme/Outer$Inner -> Inner; anonymous parts are kept for anonymous_owner()."""
    return re.split(r"[/.]", jvm_class.strip('"'))[-1]


def parse_javap(text: str) -> list[dict]:
    """One entry per class file: its name, superclass, enclosing method and calls per method."""
    out, cur, meth = [], None, None
    for line in text.splitlines():
        if line.startswith("Classfile "):
            cur, meth = {"name": None, "super": None, "enclosing": None, "calls": [], "methods": set(),
                         "synthetic": set()}, None
            out.append(cur)
        elif cur is None:
            continue
        elif m := _CLASS.match(line):
            cur["name"] = _simple(m[1])
        elif m := _SUPER.match(line):
            cur["super"] = _simple(m[1])
        elif m := _ENCLOSING.match(line):
            owner, _, name = m[1].rpartition(".")
            cur["enclosing"] = (_simple(owner), name.strip('"'))
        elif _CLINIT.match(line):
            meth = "<clinit>"
        elif m := _METHOD.match(line):
            meth = "<init>" if "." in m[1] or m[1] == cur["name"] else m[1]
            cur["methods"].add(meth)
        elif _FLAGS.match(line) and meth and not meth.startswith("lambda$"):
            cur["synthetic"].add(meth)
        elif (m := _CALL.match(line)) and meth:
            owner, _, name = m[1].rpartition(".")
            cur["calls"].append((meth, _simple(owner) if owner else cur["name"], name.strip('"')))
    return out


def reference_edges(files: list[dict], pm: ProjectModel) -> set:
    """Calls between the project's own methods, as (Class.method, Class.method)."""
    by_name = {f["name"]: f for f in files}
    source = {}                                   # class file name -> name in the project model
    for f in files:
        parts = f["name"].split("$")
        full = f"{parts[0]}${parts[-1]}"
        if not parts[-1][:1].isdigit():
            source[f["name"]] = full if full in pm.classes else parts[-1] if parts[-1] in pm.classes else None

    def node(cls, meth):
        """The project method a call names: constructors, then the class and its superclasses."""
        seen = set()
        while cls and cls not in seen:
            seen.add(cls)
            name = source.get(cls)
            if name:
                if meth in ("<init>", "<clinit>"):
                    return f"{name}.<init>"
                if any(m.name == meth for m in pm.classes[name].methods):
                    return f"{name}.{meth}"
            cls = by_name[cls]["super"] if cls in by_name else None
        return None

    def caller(f, meth):
        while re.search(r"\$\d+$", f["name"]) and f["enclosing"] is not None:
            owner, meth = f["enclosing"]
            if owner not in by_name:
                return None
            f = by_name[owner]
        if m := re.match(r"lambda\$(\w+)\$\d+$", meth):
            meth = {"new": "<init>", "static": "<clinit>"}.get(m[1], m[1])
        return node(f["name"], meth)

    edges = set()
    for f in files:
        for meth, owner, name in f["calls"]:
            if meth in f["synthetic"] or name.startswith(("lambda$", "access$")):
                continue
            if meth == name == "<init>" and owner in (f["super"], f["name"]):
                continue                          # super() or this() in a constructor
            u, v = caller(f, meth), node(owner, name)
            if u and v:
                edges.add((u, v))
    return edges


def graph_edges(pm: ProjectModel) -> dict:
    """The analyzer's edges in the same form, split into calls it saw and edges it added. A constructor
    `X.X` is the node `X.<init>`."""
    ctor = lambda n: re.sub(r"^(?:\w+\$)?(\w+)\.\1$", lambda m: n.rsplit(".", 1)[0] + ".<init>", n)
    out = {"calls": set(), "added": set()}
    for u, v, d in build_call_graph(pm).edges(data=True):
        u, v = ctor(u), ctor(v)
        if u != v or not u.endswith(".<init>"):
            out["added" if d else "calls"].add((u, v))
    return out


def score(ref: set, mine: dict) -> dict:
    every = mine["calls"] | mine["added"]
    hit = ref & every
    return {"reference_calls": len(ref), "found": len(hit), "recall": round(len(hit) / len(ref), 4) if ref else None,
            "graph_calls": len(mine["calls"]),
            "precision": round(len(ref & mine["calls"]) / len(mine["calls"]), 4) if mine["calls"] else None,
            "missed": sorted(ref - every)}


def javap(classes: Path, exe: str = "javap", batch: int = 60) -> str:
    files = [str(p) for p in sorted(Path(classes).rglob("*.class"))]
    out = []
    for i in range(0, len(files), batch):
        p = subprocess.run([exe, "-c", "-p", "-v", *files[i:i + batch]], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=300)
        if p.returncode:
            raise RuntimeError(p.stderr[-500:] or "javap failed")
        out.append(p.stdout)
    return "\n".join(out)
