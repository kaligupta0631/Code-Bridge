"""Member-level units for the model (FR-M1).

Whole classes are too long for CodeT5+ (every DAO class and most web classes are over 1,024 tokens)
and too slow to generate on a CPU. Every rule in rule_based.py changes one method into one method,
plus the class header, so the model works on units instead:

  header  the class without its methods: package, imports, annotations, declaration, fields,
          constructors. The prompt says which layer it is, the URL path of a servlet or Struts
          action (from web.xml / struts-config, not in the class), and `jdbc` if a method opens a
          JDBC connection (the migrated header then needs an injected DataSource).
  method  one method, sent only if it uses a legacy API (servlet, Struts, JAX-RS, JDBC connection).
          Other methods are kept as they are, as the rules keep them.

`assemble()` puts the header and the methods back together; `canonical()` gives the same layout
for any class, so model output and rule output can be compared line for line.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..analysis.javaparse import _PARSER

MODEL_LAYERS = ("web", "service", "dao")
LEGACY_API = re.compile(r"javax\.servlet|\bHttpServlet(Request|Response)\b|\bAction(Form|Mapping|Forward)\b|"
                        r"@(GET|POST|PUT|DELETE|Path|Produces|Consumes|QueryParam|PathParam|FormParam)\b|"
                        r"\.getConnection\(")
JDBC = re.compile(r"\.getConnection\(")
COMMENTS = ("line_comment", "block_comment")


@dataclass
class Split:
    header: str          # the class without its methods, ending with the class's closing brace
    methods: list[str]   # each method's lines (with any comment right above it), in source order


@dataclass
class Unit:
    kind: str            # "header" or "method"
    index: int           # method number, -1 for the header
    source: str
    prompt: str


def _top_class(root):
    for n in root.named_children:
        if n.type in ("class_declaration", "interface_declaration", "enum_declaration"):
            return n
    return None


def split_class(text: str) -> Split | None:
    """Cut a class into header and methods. None if it does not parse or a method shares a line with other code."""
    data = text.encode()
    root = _PARSER.parse(data).root_node
    cls = _top_class(root)
    if root.has_error or cls is None or cls.type != "class_declaration":
        return None
    members = cls.child_by_field_name("body").named_children
    lines = text.split("\n")
    taken = [False] * len(lines)
    methods = []
    for i, m in enumerate(members):
        if m.type != "method_declaration":
            continue
        first = m.start_point[0]
        j = i - 1
        while j >= 0 and members[j].type in COMMENTS and members[j].end_point[0] == first - 1 \
                and (j == 0 or members[j - 1].end_point[0] < members[j].start_point[0]):
            first = members[j].start_point[0]
            j -= 1
        last = m.end_point[0]
        lead, tail = members[j + 1], lines[last].encode()[m.end_point[1]:]   # tree-sitter columns are bytes
        if lead.start_point[1] != len(lines[first].encode()) - len(lines[first].lstrip().encode()) or tail.strip():
            return None
        if any(n is not m and n.start_point[0] <= last and n.end_point[0] >= first
               for n in members[j + 1:] if n.type not in COMMENTS):
            return None
        for r in range(first, last + 1):
            taken[r] = True
        methods.append("\n".join(lines[first:last + 1]))
    header = "\n".join(l for l, t in zip(lines, taken) if not t)
    return Split(_tidy(header), methods)


def _tidy(s: str) -> str:
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    s = re.sub(r"\{\n\n+(\s*\})", r"{\n\1", s)       # no blank line left between `{` and `}`
    s = re.sub(r"\n\n+(\}\s*)$", r"\n\1", s)         # none before the class's closing brace
    return s.strip("\n") + "\n"


def assemble(header: str, methods: list[str]) -> str:
    """Header plus methods: the methods go, in order, before the class's closing brace."""
    h = header.rstrip()
    if not h.endswith("}"):
        raise ValueError("header does not end with the class's closing brace")
    body, close = h[:-1].rstrip("\n"), "}"
    parts = [body] + ["\n" + m.rstrip() for m in methods]
    return _tidy("\n".join(parts) + "\n" + close + "\n")


def canonical(text: str) -> str:
    """The class in assemble()'s layout (or unchanged if it cannot be split)."""
    sp = split_class(text)
    return assemble(sp.header, sp.methods) if sp else _tidy(text)


def header_prompt(layer: str, header: str, path: str | None, jdbc: bool) -> str:
    ctx = (f" path=/{path.strip('/')}" if path else "") + (" jdbc" if jdbc else "")
    return f"migrate {layer} header{ctx}: {header}"


def method_prompt(layer: str, method: str) -> str:
    return f"migrate {layer} method: {method}"


def units(layer: str, text: str, path: str | None = None) -> tuple[Split, list[Unit]] | None:
    """The units the model is asked about for one class (header first), or None if it cannot be split."""
    sp = split_class(text)
    if sp is None:
        return None
    jdbc = any(JDBC.search(m) for m in sp.methods)
    out = [Unit("header", -1, sp.header, header_prompt(layer, sp.header, path, jdbc))]
    out += [Unit("method", i, m, method_prompt(layer, m)) for i, m in enumerate(sp.methods) if LEGACY_API.search(m)]
    return sp, out


def class_name(text: str) -> str | None:
    root = _PARSER.parse(text.encode()).root_node
    cls = _top_class(root)
    if cls is None or cls.child_by_field_name("name") is None:
        return None
    return cls.child_by_field_name("name").text.decode()
