"""T26 (FR-T5): static mutable collections of a Spring bean -> one injected, thread-safe bean.

`public static Map CACHE = new HashMap();` in a service is one map for the whole application, written by
every request thread at once. The rule moves such fields to a generated `<Class>State` component that holds
them in synchronized collections, and the class gets that component through its constructor.

Kept the same on purpose:
  - one instance per application (a singleton bean), as the static field was;
  - null keys and values still work (a synchronized HashMap, not a ConcurrentHashMap, which rejects them);
  - `new XService()` still compiles, for the characterization tests that build the class themselves.
Left alone and logged: fields other classes use, types that are not plain collections, shadowed names, and
classes that already have a constructor.
"""
from __future__ import annotations

import re

from ..analysis.javaparse import _PARSER, txt, walk

# declared or created type -> (interface kept in the state class, Collections wrapper, default class)
_KINDS = {"Map": ("Map", "synchronizedMap", "HashMap"), "HashMap": ("Map", "synchronizedMap", "HashMap"),
          "LinkedHashMap": ("Map", "synchronizedMap", "LinkedHashMap"),
          "List": ("List", "synchronizedList", "ArrayList"), "ArrayList": ("List", "synchronizedList", "ArrayList"),
          "Set": ("Set", "synchronizedSet", "HashSet"), "HashSet": ("Set", "synchronizedSet", "HashSet")}
_TYPE = re.compile(r"^(\w+)\s*(<.*>)?$", re.S)
_NEW = re.compile(r"^new\s+(\w+)\s*(?:<.*>)?\s*\(\s*\)$", re.S)


def _accessor(field: str) -> str:
    """CACHE -> cache, ORDER_CACHE -> orderCache, lastOrders -> lastOrders."""
    if "_" not in field and not field.isupper():
        return field
    head, *rest = field.lower().split("_")
    return head + "".join(p.capitalize() for p in rest)


def _static_fields(cnode):
    """(field node, name, declared type, initializer) of every static, non-final field."""
    for f in cnode.child_by_field_name("body").named_children:
        if f.type != "field_declaration":
            continue
        mods = next((txt(c) for c in f.children if c.type == "modifiers"), "")
        if "static" not in mods.split() or "final" in mods.split():
            continue
        decls = [c for c in f.named_children if c.type == "variable_declarator"]
        value = decls[0].child_by_field_name("value")
        yield (f, txt(decls[0].child_by_field_name("name")), txt(f.child_by_field_name("type")),
               txt(value) if value is not None else "", len(decls) == 1)


def _plan(cnode, cls, used_elsewhere):
    """What to move and what to leave: ([(node, name, interface, type arguments, wrapper, class)], [(name, why)])."""
    names_declared = {txt(n.child_by_field_name("name")) for n in walk(cnode)
                      if n.type in ("formal_parameter", "variable_declarator", "enhanced_for_statement",
                                    "catch_formal_parameter", "resource") and n.child_by_field_name("name") is not None
                      and not (n.parent.type == "field_declaration")}
    move, leave = [], []
    for node, name, jtype, value, single in _static_fields(cnode):
        t, new = _TYPE.match(jtype), _NEW.match(value)
        if not (single and t and new and t[1] in _KINDS and new[1] in _KINDS
                and _KINDS[t[1]][0] == _KINDS[new[1]][0]):
            leave.append((name, "not a plain collection"))
        elif used_elsewhere(cls, name):
            leave.append((name, "other classes use it"))
        elif name in names_declared:
            leave.append((name, "a local variable has the same name"))
        else:
            iface, wrapper, _ = _KINDS[t[1]]
            args = t[2] or ("<Object, Object>" if iface == "Map" else "<Object>")
            move.append((node, name, iface, args, wrapper, _KINDS[new[1]][2]))
    return move, leave


def _state_class(pkg, cls, move) -> str:
    ifaces = sorted({iface for _, _, iface, *_ in move})
    impls = sorted({impl for *_, impl in move})
    imports = sorted(["java.util.Collections"] + [f"java.util.{n}" for n in {*ifaces, *impls}])
    out = [f"package {pkg};", "", *(f"import {i};" for i in imports),
           "import org.springframework.stereotype.Component;", "",
           f"/** State shared by all requests, once static fields of {cls}. Every collection is synchronized;",
           " *  hold its lock while iterating over it. */", "@Component", f"public class {cls}State {{", ""]
    for _, name, iface, args, wrapper, impl in move:
        out.append(f"    private final {iface}{args} {_accessor(name)} = Collections.{wrapper}(new {impl}<>());")
    for _, name, iface, args, *_ in move:
        out += ["", f"    public {iface}{args} {_accessor(name)}() {{", f"        return {_accessor(name)};", "    }"]
    return "\n".join(out + ["}", ""])


def inject_shared_state(text: str, cls: str, log: list, used_elsewhere=lambda cls, field: False
                        ) -> tuple[str, str | None]:
    """Returns (new class text, text of the `<cls>State` component or None when nothing was moved)."""
    data = text.encode()
    cnode = next((n for n in _PARSER.parse(data).root_node.named_children if n.type == "class_declaration"), None)
    if cnode is None or not re.search(r"^@(Service|Repository)\b", text, re.M):
        return text, None
    move, leave = _plan(cnode, cls, used_elsewhere)
    has_ctor = any(n.type == "constructor_declaration" for n in cnode.child_by_field_name("body").named_children)
    taken = {txt(n) for n in walk(cnode) if n.type == "identifier"}
    if move and (has_ctor or "sharedState" in taken):
        leave += [(m[1], "the class has its own constructor" if has_ctor else "sharedState is already a name here")
                  for m in move]
        move = []
    for name, why in leave:
        log.append(f"{cls}: static field {name} left for the reviewer ({why})")
    if not move:
        return text, None

    moved = {m[1] for m in move}
    fields = [m[0] for m in move]
    edits = []
    for n in walk(cnode):
        if n.type != "identifier" or txt(n) not in moved or any(f.start_byte <= n.start_byte < f.end_byte
                                                                for f in fields):
            continue
        use, p = n, n.parent
        if p.type == "field_access" and p.child_by_field_name("field") == n:
            if txt(p.child_by_field_name("object")) not in (cls, "this"):
                continue                                    # other.CACHE: some other class's field
            use = p
        elif p.type == "method_invocation" and p.child_by_field_name("name") == n:
            continue                                        # a method that happens to have the same name
        edits.append((use.start_byte, use.end_byte, f"sharedState.{_accessor(txt(n))}()"))
    state = f"{cls}State"
    ctor = (f"private final {state} sharedState;\n\n"
            f"    /** For plain Java callers and tests; Spring uses the constructor below. */\n"
            f"    public {cls}() {{\n        this(new {state}());\n    }}\n\n"
            f"    @Autowired\n    public {cls}({state} sharedState) {{\n"
            f"        this.sharedState = sharedState;\n    }}")
    for i, f in enumerate(fields):
        start, end = f.start_byte, f.end_byte
        if i:                                               # the whole line goes; the first one becomes the ctor
            start = data.rfind(b"\n", 0, start) + 1
            end = data.find(b"\n", end) + 1
        edits.append((start, end, ctor if i == 0 else ""))
    for start, end, new in sorted(edits, reverse=True):
        data = data[:start] + new.encode() + data[end:]
    text = data.decode()
    text = re.sub(r"^(package [^;]+;\n)", r"\1" + "\nimport org.springframework.beans.factory.annotation.Autowired;",
                  text, count=1, flags=re.M)
    body = re.sub(r"^import [^\n]*\n", "", text, flags=re.M)
    for name in sorted(_KINDS):
        if not re.search(rf"\b{name}\b", body):
            text = text.replace(f"import java.util.{name};\n", "")
    pkg = re.search(r"^package ([^;]+);", text, re.M)[1]
    log.append(f"{cls}: T26 static {', '.join(sorted(moved))} -> injected thread-safe {state}")
    return text, _state_class(pkg, cls, move)
