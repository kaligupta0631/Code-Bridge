"""Static analyses used by the Dependency Graph, Risk & Dead-Code, Comprehension
and Security agents. All deterministic, CPU-only, no model."""
from __future__ import annotations

import re
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import networkx as nx

from .javaparse import ProjectModel, txt, walk
from ..generator.domains import STRUTS_DEP, VULNERABLE_DEPS

HTTP_ANNOTATIONS = {"GET", "POST", "PUT", "DELETE", "GetMapping", "PostMapping", "PutMapping",
                    "DeleteMapping", "RequestMapping", "PatchMapping"}
SERVLET_ENTRY_METHODS = {"doGet", "doPost", "doPut", "doDelete", "service", "init", "destroy"}
SPRING_COMPONENTS = {"RestController", "Controller", "Service", "Repository", "Component",
                     "SpringBootApplication", "Configuration"}


# ----------------------------------------------------------------------------
# call graph
# ----------------------------------------------------------------------------
# Analyses added for the harder variants (FR-G16). Each can be switched off to measure what it
# contributes (scripts/batch_eval.py --ablate); with all four off the analyzer behaves as in M1.
FEATURES = ("dispatch", "reflection", "nested_ifs", "predicates", "jee")

# "jee": what a Java EE container calls on real projects (FR-T8). Generated projects use none of it.
JEE_COMPONENTS = {"WebServlet", "WebFilter", "WebListener", "ServerEndpoint", "ClientEndpoint", "MessageDriven",
                  "Provider", "ApplicationPath", "FacesConverter", "FacesValidator", "FacesComponent", "Named",
                  "ManagedBean", "Stateless", "Stateful", "Singleton", "ApplicationScoped", "RequestScoped",
                  "SessionScoped", "ConversationScoped", "Dependent", "Interceptor", "Decorator", "Entity",
                  "Embeddable", "MappedSuperclass", "Converter", "Startup"}
JEE_CALLBACKS = {"PostConstruct", "PreDestroy", "Schedule", "Schedules", "Timeout", "AroundInvoke",
                 "AroundConstruct", "AroundTimeout", "PrePersist", "PostPersist", "PreUpdate", "PostUpdate",
                 "PreRemove", "PostRemove", "PostLoad", "OnOpen", "OnClose", "OnMessage", "OnError", "Produces",
                 "Disposes", "Override"}
OBJECT_METHODS = {"toString", "equals", "hashCode", "finalize", "clone", "readObject", "writeObject",
                  "readResolve", "writeReplace", "close", "run", "call", "compareTo", "compare", "iterator"}
_disabled: set = set()


@contextmanager
def ablation(*names: str):
    """Temporarily switch off some of FEATURES."""
    unknown = set(names) - set(FEATURES)
    if unknown:
        raise ValueError(f"unknown analysis feature(s) {sorted(unknown)}; choose from {FEATURES}")
    saved = set(_disabled)
    _disabled.update(names)
    try:
        yield
    finally:
        _disabled.clear()
        _disabled.update(saved)


def enabled(feature: str) -> bool:
    return feature not in _disabled


COMMENTS = ("line_comment", "block_comment")
REFLECT_LOOKUP = {"getMethod": "public", "getDeclaredMethod": "declared"}


def _resolve(pm: ProjectModel, cls, m, recv):
    """Static type of a receiver expression, or None for chained or external expressions."""
    if recv is None or recv == "this":
        return cls.name
    if recv in m.locals:
        return m.locals[recv]
    if recv in m.params:
        return m.params[recv]
    if recv in cls.fields:
        return cls.fields[recv]
    if recv in pm.classes:
        return recv
    return None


def subtypes(pm: ProjectModel) -> dict:
    """Project type -> every project class that extends or implements it, directly or not."""
    direct = defaultdict(set)
    for c in pm.classes.values():
        for t in ([c.superclass] if c.superclass else []) + c.interfaces:
            if t in pm.classes and t != c.name:
                direct[t].add(c.name)
    out = {}
    for t in direct:
        seen, todo = set(), list(direct[t])
        while todo:
            x = todo.pop()
            if x not in seen:
                seen.add(x)
                todo += direct.get(x, ())
        out[t] = seen
    return out


def _string_value(n):
    return txt(n)[1:-1] if n is not None and n.type == "string_literal" else None


def _name_prefix(n):
    """Literal prefix of a computed name such as "audit" + kind (None if there is none)."""
    while n is not None and n.type == "binary_expression" and txt(n.child_by_field_name("operator")) == "+":
        n = n.child_by_field_name("left")
    return _string_value(n)


def _reflective_targets(pm: ProjectModel, tcls: str, name_node, lookup: str) -> list:
    """Methods of tcls that Class.getMethod(name, ..) can return for this name expression. A literal
    names one method; a computed name keeps the methods matching its literal prefix (all, if none)."""
    c = pm.classes.get(tcls)
    if c is None:
        return []
    exact, prefix = _string_value(name_node), _name_prefix(name_node)
    out = []
    for m in c.methods:
        if m.is_ctor or (lookup == "public" and "public" not in m.modifiers):
            continue
        if (exact is not None and m.name == exact) or (exact is None and m.name.startswith(prefix or "")):
            out.append(m.key)
    return out


def _invocations(m):
    for n in walk(m.node):
        if n.type == "method_invocation":
            args = n.child_by_field_name("arguments")
            yield n, [a for a in (args.named_children if args is not None else []) if a.type not in COMMENTS]


def reflective_wrappers(pm: ProjectModel) -> dict:
    """Methods that look a method up by name on one of their parameters,
    e.g. invoke(Object target, String name, ..) { target.getClass().getMethod(name, ..) }.
    Returns {"Class.method": (target parameter index, name parameter index, lookup kind)}."""
    out = {}
    for c in pm.classes.values():
        for m in c.methods:
            pnames = list(m.params)
            for n, args in _invocations(m):
                lookup = REFLECT_LOOKUP.get(txt(n.child_by_field_name("name")))
                obj = n.child_by_field_name("object")
                if lookup and args and obj is not None and obj.type == "method_invocation" \
                        and txt(obj.child_by_field_name("name")) == "getClass":
                    tgt, nm = txt(obj.child_by_field_name("object")), txt(args[0])
                    if tgt in pnames and nm in pnames:
                        out[m.key] = (pnames.index(tgt), pnames.index(nm), lookup)
    return out


def build_call_graph(pm: ProjectModel) -> nx.DiGraph:
    """Nodes are Class.method (overloads share a node) and Class.<init>. Edge kinds:
    plain calls; `dispatch` edges from a supertype method to each override (followed by dead_code()
    only once that subtype is instantiated); `reflective` edges from a Class.getMethod(name) site, or
    from a call to a reflective wrapper, to the methods the name can denote."""
    g = nx.DiGraph()
    by_name = defaultdict(set)
    for c in pm.classes.values():
        g.add_node(f"{c.name}.<init>", cls=c.name, kind="init")
        for m in c.methods:
            g.add_node(m.key, cls=c.name, kind="method", file=m.file, start=m.start)
            by_name[m.name].add(c.name)

    def nested(cls, t):
        """Two files may each have a nested class T: inside a file, T is its own one."""
        own = f"{Path(cls.file).stem}${t}"
        return own if own in pm.classes and enabled("jee") else t

    def resolve(cls, m, recv):
        t = _resolve(pm, cls, m, recv)
        return t if t is None or t == cls.name else nested(cls, t)

    def declaring(t, name):
        """The class whose method a call through type t names: t itself or the superclass it inherits from."""
        sup, seen = t, set()
        while enabled("jee") and sup in pm.classes and sup not in seen:
            if f"{sup}.{name}" in g:
                return sup
            seen.add(sup)
            sup = pm.classes[sup].superclass
        return t

    for c in pm.classes.values():
        init = f"{c.name}.<init>"
        for m in c.methods:
            if m.is_ctor:
                g.add_edge(init, m.key)
        for t in c.init_news:
            if t in pm.classes:
                g.add_edge(init, f"{t}.<init>")
        for m in c.methods:
            for recv, name, _ in m.calls:
                t = declaring(resolve(c, m, recv), name)
                if t is not None:
                    if t in pm.classes and f"{t}.{name}" in g:
                        g.add_edge(m.key, f"{t}.{name}")
                elif name in by_name:  # unknown receiver: link every project method with that name
                    for owner in by_name[name]:
                        g.add_edge(m.key, f"{owner}.{name}")
            for t in m.news:
                if t in pm.classes:
                    g.add_edge(m.key, f"{nested(c, t)}.<init>")

    # field initializers and { } blocks run with the constructor; the static ones as soon as the class is used,
    # so dead_code() follows them from any reached member of the class (graph attribute class_init)
    g.graph["class_init"] = defaultdict(set)
    for c in (pm.classes.values() if enabled("jee") else ()):
        for static, locs, calls, news in c.init_blocks:
            targets = {f"{nested(c, t)}.<init>" for t in news if t in pm.classes}
            for recv, name, _ in calls:
                t = declaring(resolve(c, SimpleNamespace(locals=locs, params={}), recv), name)
                owners = [t] if t is not None else by_name.get(name, ())
                targets |= {f"{o}.{name}" for o in owners if f"{o}.{name}" in g}
            g.add_edges_from((f"{c.name}.<init>", v) for v in sorted(targets))
            if static:
                g.graph["class_init"][c.name] |= targets

    # dynamic dispatch: a call through a supertype can reach every override
    for sup, subs in (subtypes(pm).items() if enabled("dispatch") else ()):
        for m in pm.classes[sup].methods:
            for sub in sorted(subs):
                if f"{sub}.{m.name}" in g and any(x.name == m.name for x in pm.classes[sub].methods):
                    g.add_edge(m.key, f"{sub}.{m.name}", dispatch=sub)

    # reflection: wrappers called with (target, "name"), and direct x.getClass().getMethod("name")
    wrappers = reflective_wrappers(pm)
    for c in (pm.classes.values() if enabled("reflection") else ()):
        for m in c.methods:
            for n, args in _invocations(m):
                name = txt(n.child_by_field_name("name"))
                obj = n.child_by_field_name("object")
                recv = txt(obj) if obj is not None else None
                t = resolve(c, m, recv)
                key = f"{t}.{name}" if t else next((f"{o}.{name}" for o in sorted(by_name.get(name, ()))
                                                     if f"{o}.{name}" in wrappers), None)
                targets = []
                if key in wrappers and m.key != key:
                    ti, ni, lookup = wrappers[key]
                    if max(ti, ni) < len(args):
                        tcls = resolve(c, m, txt(args[ti]))
                        targets = _reflective_targets(pm, tcls, args[ni], lookup) if tcls else []
                elif name in REFLECT_LOOKUP and args and obj is not None and obj.type == "method_invocation" \
                        and txt(obj.child_by_field_name("name")) == "getClass":
                    tcls = resolve(c, m, txt(obj.child_by_field_name("object")))
                    if tcls and m.key not in wrappers:
                        targets = _reflective_targets(pm, tcls, args[0], REFLECT_LOOKUP[name])
                for tk in targets:
                    g.add_edge(m.key, tk, reflective=True)
    return g


JEE_WEB = {"WebServlet": SERVLET_ENTRY_METHODS | {"doHead", "doOptions", "doTrace", "getServletInfo",
                                                 "getLastModified"},
           "WebFilter": {"init", "doFilter", "destroy"}}


def _property(name: str) -> str:
    """JavaBeans property of an accessor, as java.beans.Introspector names it: the rest after get/set/is,
    decapitalised unless its first two letters are capitals (getTSIA -> TSIA, setmaxQuotes -> maxQuotes)."""
    p = re.sub(r"^(get|set|is)(?=\w)", "", name)
    if p == name or (len(p) > 1 and p[:2].isupper()):
        return p
    return p[:1].lower() + p[1:]


def _observes(m) -> bool:
    params = m.node.child_by_field_name("parameters") if m.node is not None else None
    return params is not None and "@Observes" in txt(params)


def jee_entry_points(pm: ProjectModel) -> tuple[set, dict]:
    """Container-called code in a real Java EE project: (roots, waiting). Roots: constructors of container
    classes (annotated components, classes named in descriptors or views), lifecycle and event callbacks,
    and every method or bean property named in a JSP/JSF view (EL and scriptlets; matched by name, as for
    unresolved receivers). Waiting: methods a framework calls once their class exists (callbacks of an
    external supertype: overrides, Object methods, every public method of a class with an external
    non-marker supertype), keyed by "Class.<init>"."""
    roots, waiting = set(), defaultdict(list)
    if not enabled("jee"):
        return roots, waiting
    words = set()
    for text in pm.views.values():
        words.update(re.findall(r"[A-Za-z_]\w*", text))
    declared = set(pm.declared_classes)
    project = set(pm.classes)
    markers = {"Serializable", "Cloneable", "Object", None}
    created = {t for m in pm.all_methods() for t in m.news}
    for c in pm.classes.values():
        ext = [t for t in [c.superclass, *c.interfaces]
               if t not in project and (t.rsplit(".", 1)[-1] if t else t) not in markers]
        header = pm.sources.get(c.file, "").splitlines()[max(c.start - 1, 0):c.start + 12]
        # classes named as literals in a component's annotations: WebSocket encoders/decoders, listeners
        if JEE_COMPONENTS & set(c.annotations):
            for lit in re.findall(r"(\w+)\.class\b", "\n".join(header).split("{", 1)[0]):
                roots.add(f"{lit}.<init>")
        if {"Remote", "WebService"} & set(c.annotations):   # called by clients outside the application
            roots.update(m.key for m in c.methods)
        if JEE_COMPONENTS & set(c.annotations) or c.name in declared or c.name in words \
                or ("$" in c.name and c.name.split("$")[1] in created):
            roots.add(f"{c.name}.<init>")
        web = set().union(*(JEE_WEB.get(a, set()) for a in c.annotations))
        for m in c.methods:
            prop = _property(m.name)
            if (JEE_CALLBACKS - {"Override"}) & set(m.annotations) or _observes(m) or m.name in web \
                    or m.name in words or (prop != m.name and prop in words):
                roots.add(m.key)
            elif m.name in OBJECT_METHODS or ("Override" in m.annotations and (ext or c.superclass is None)) \
                    or (ext and re.search(r"\b(public|protected)\b", m.modifiers) and "static" not in m.modifiers):
                waiting[f"{c.name}.<init>"].append(m.key)
    return roots, waiting


def entry_points(pm: ProjectModel) -> set:
    eps = set()
    struts = {t for _, t in pm.struts_actions}
    for c in pm.classes.values():
        is_servlet = c.name in pm.web_entry_classes
        is_struts = c.name in struts
        is_jaxrs = "Path" in c.annotations
        is_spring = bool(SPRING_COMPONENTS & set(c.annotations))
        if not (is_servlet or is_struts or is_jaxrs or is_spring):
            for m in c.methods:  # plain main() is an entry too
                if m.name == "main" and "static" in m.modifiers:
                    eps.add(m.key)
            continue
        eps.add(f"{c.name}.<init>")
        for m in c.methods:
            if (is_servlet and m.name in SERVLET_ENTRY_METHODS) or (is_struts and m.name == "execute") \
                    or (HTTP_ANNOTATIONS & set(m.annotations)) or m.name == "main" \
                    or ("Bean" in m.annotations):
                eps.add(m.key)
    return eps


# ----------------------------------------------------------------------------
# dead code
# ----------------------------------------------------------------------------
def dead_code(pm: ProjectModel, g: nx.DiGraph) -> dict:
    eps = entry_points(pm)
    jee_roots, waiting = jee_entry_points(pm)   # waiting: "Sub.<init>" -> methods reachable once Sub exists
    eps |= jee_roots
    reached = set()
    frontier = list(eps)
    while frontier:
        n = frontier.pop()
        if n in reached:
            continue
        reached.add(n)
        frontier += g.graph.get("class_init", {}).get(n.split(".")[0], ())
        # bean accessors are used reflectively (JSP EL, serializers) once the class is used
        if n.endswith(".<init>"):
            c = pm.classes.get(n.split(".")[0])
            if c is not None and c.is_bean:
                frontier += [m.key for m in c.methods if re.match(r"(get|set|is)[A-Z]", m.name)]
            frontier += waiting.pop(n, [])
        for v in (g.successors(n) if n in g else ()):
            sub = g.edges[n, v].get("dispatch")
            # rapid type analysis: an override counts only if its class is ever created
            if sub and f"{sub}.<init>" not in reached:
                waiting[f"{sub}.<init>"].append(v)
            else:
                frontier.append(v)

    dead_methods, dead_classes = [], []
    for c in pm.classes.values():
        cls_nodes = [f"{c.name}.<init>"] + [m.key for m in c.methods]
        static_used = any(k in reached for k in cls_nodes)
        if not static_used:
            dead_classes.append({"class": c.name, "file": c.file, "start_line": c.start, "end_line": c.end})
        for m in c.methods:
            if m.key not in reached:
                dead_methods.append({"class": c.name, "method": m.name, "file": m.file,
                                     "start_line": m.start, "end_line": m.end,
                                     "reason": "class never used" if not static_used else "no path from any entry point"})

    # dead branches guarded by a constant false flag
    dead_branches = []
    for c in pm.classes.values():
        false_consts = {f for f, v in c.field_values.items()
                        if v == "false" and "final" in c.field_mods[f] and "static" in c.field_mods[f]}
        for m in c.methods:
            for n in walk(m.node):
                if n.type == "if_statement":
                    cond = txt(n.child_by_field_name("condition")).strip("() ")
                    if cond == "false" or cond in false_consts:
                        dead_branches.append({"class": c.name, "method": m.name, "file": m.file,
                                              "start_line": n.start_point[0] + 1, "end_line": n.end_point[0] + 1,
                                              "guard": cond})
    return {"entry_points": sorted(eps), "reached": len(reached), "dead_methods": dead_methods,
            "dead_classes": dead_classes, "dead_branches": dead_branches}


def also_needed(pm: ProjectModel, g: nx.DiGraph, dead: dict, name: str) -> list:
    """Dead code that must stay when a reviewer keeps `name` (a class or Class.method), or the project would not
    compile: what the kept code calls, creates or names, the methods it overrides or that override it, and so on."""
    gone = {d["class"] for d in dead["dead_classes"]}
    unused = {f"{d['class']}.{d['method']}" for d in dead["dead_methods"]}
    need, todo = {name}, [name]
    while todo:
        cls, _, method = todo.pop().partition(".")
        c = pm.classes.get(cls)
        if c is None:
            continue
        if method and cls in gone:                       # a method cannot stay without its class
            found = {cls}
        else:
            kept = [m for m in c.methods if not method or m.name == method]
            nodes = [m.key for m in kept] + ([] if method else [f"{cls}.<init>"])
            found = {v for n in nodes if n in g for v in g.successors(n)}
            found |= {u for n in nodes if n in g for u in g.predecessors(n) if g.edges[u, n].get("dispatch")}
            found |= set(g.graph.get("class_init", {}).get(cls, ()))
            words = {w for n in ([m.node for m in kept] if method else [c.node]) for w in re.findall(r"\w+", txt(n))}
            found |= gone & words
        for v in found:
            v = v.split(".")[0] if v.split(".")[0] in gone else v
            if v not in need and (v in gone or v in unused):
                need.add(v)
                todo.append(v)
    return sorted(need - {name})


def naive_dead_code(pm: ProjectModel, g: nx.DiGraph) -> list:
    """Baseline: a method is dead if nothing calls it (no transitive reasoning)."""
    eps = entry_points(pm)
    out = []
    for c in pm.classes.values():
        for m in c.methods:
            if m.key in eps or (c.is_bean and re.match(r"(get|set|is)[A-Z]", m.name)) or m.is_ctor:
                continue
            if g.in_degree(m.key) == 0:
                out.append({"class": c.name, "method": m.name, "file": m.file})
    return out


# ----------------------------------------------------------------------------
# smells
# ----------------------------------------------------------------------------
SQL_RE = re.compile(r'"\s*(SELECT|INSERT|UPDATE|DELETE)\b', re.I)
CLONE_MIN_STATEMENTS = 5   # copy_paste: this many consecutive statements repeated verbatim in one class


def copy_paste_spans(c) -> list[tuple[int, int]]:
    """Type-1 clones inside one class: a run of >= CLONE_MIN_STATEMENTS consecutive statements whose
    text (whitespace-normalised) appears again elsewhere in the class. Each copy is one span.

    Scope is deliberately the class: across classes, generated (and real) DAOs share long runs of
    JDBC boilerplate that a per-project clone detector such as PMD CPD would report instead."""
    k = CLONE_MIN_STATEMENTS
    blocks = []
    for m in c.methods:
        for n in walk(m.node):
            if n.type in ("block", "constructor_body"):
                stmts = [s for s in n.named_children if s.type not in ("line_comment", "block_comment")]
                if len(stmts) >= k:
                    blocks.append(stmts)
    windows = defaultdict(list)
    for bi, stmts in enumerate(blocks):
        texts = [" ".join(txt(s).split()) for s in stmts]
        for i in range(len(stmts) - k + 1):
            windows[tuple(texts[i:i + k])].append((bi, i))
    marked = defaultdict(set)
    for occ in windows.values():
        for a, (bi, i) in enumerate(occ):
            if any(bj != bi or abs(j - i) >= k for b, (bj, j) in enumerate(occ) if b != a):
                marked[bi].update(range(i, i + k))
    spans = []
    for bi, idx in marked.items():
        idx = sorted(idx)
        run_start = prev = idx[0]
        for i in idx[1:] + [None]:
            if i is not None and i == prev + 1:
                prev = i
                continue
            stmts = blocks[bi]
            spans.append((stmts[run_start].start_point[0] + 1, stmts[prev].end_point[0] + 1))
            if i is not None:
                run_start = prev = i
    # a cloned statement that contains a block also clones that block's statements: keep the outer span
    return sorted(s for s in set(spans)
                  if not any(o != s and o[0] <= s[0] and s[1] <= o[1] for o in spans))


def _enclosing(n, types):
    p = n.parent
    while p is not None and p.type not in types:
        p = p.parent
    return p


def _outermost(n, types, stop=("method_declaration", "constructor_declaration", "class_body")):
    """Outermost ancestor of one of `types` inside the enclosing method."""
    found, p = None, n.parent
    while p is not None and p.type not in stop:
        if p.type in types:
            found = p
        p = p.parent
    return found


def smells(pm: ProjectModel) -> list:
    out = []

    def add(t, c, start, end, detail=""):
        out.append({"type": t, "class": c.name, "file": c.file, "start_line": start, "end_line": end,
                    "detail": detail})

    for c in pm.classes.values():
        nmeth = len(c.methods)
        if not c.is_bean and (nmeth >= 9 or c.end - c.start > 200):
            add("god_class", c, c.start, c.end, f"{nmeth} methods, {c.end - c.start + 1} lines")
        for f, mods in c.field_mods.items():
            if "static" in mods and "final" not in mods:
                n = c.field_nodes[f]
                add("static_mutable", c, n.start_point[0] + 1, n.end_point[0] + 1, f"static field {f}")
        for start, end in copy_paste_spans(c):
            add("copy_paste", c, start, end, f"{CLONE_MIN_STATEMENTS}+ statements repeated in {c.name}")
        for m in c.methods:
            if m.loc > 40:
                add("long_method", c, m.start, m.end, f"{m.name}: {m.loc} lines")
            seen_magic = set()
            for n in walk(m.node):
                if n.type == "method_invocation" and txt(n.child_by_field_name("name")) in (
                        "executeQuery", "executeUpdate", "execute", "prepareStatement", "addBatch"):
                    args = n.child_by_field_name("arguments")
                    for a in args.named_children if args is not None else []:
                        if a.type == "binary_expression" and SQL_RE.search(txt(a)):
                            add("sql_concat", c, n.start_point[0] + 1, n.end_point[0] + 1, txt(a)[:80])
                elif n.type == "catch_clause":
                    blk = n.child_by_field_name("body")
                    stmts = [s for s in blk.named_children if s.type != "line_comment" and s.type != "block_comment"]
                    if not stmts or all(re.search(r"printStackTrace|System\.(out|err)\.print", txt(s)) for s in stmts):
                        add("swallowed_exception", c, n.start_point[0] + 1, n.end_point[0] + 1, m.name)
                elif n.type in ("decimal_integer_literal", "decimal_floating_point_literal"):
                    val = txt(n).rstrip("dDfFlL")
                    try:
                        if float(val) in (0.0, 1.0):
                            continue
                    except ValueError:
                        continue
                    if n.parent is not None and n.parent.type in ("binary_expression",):
                        host = _enclosing(n, ("if_statement", "expression_statement", "local_variable_declaration",
                                              "return_statement"))
                        # report the outermost if that hosts the literal (nested ifs are one site)
                        ifh = (_outermost if enabled("nested_ifs") else _enclosing)(n, ("if_statement",))
                        host = ifh or host
                        if host is not None:
                            span = (host.start_point[0] + 1, host.end_point[0] + 1)
                            if span not in seen_magic:
                                seen_magic.add(span)
                                add("magic_number", c, *span, txt(n))
    return out


# ----------------------------------------------------------------------------
# business rules (Comprehension agent)
# ----------------------------------------------------------------------------
CMP_OPS = {">", "<", ">=", "<=", "==", "!="}
CONST_RE = re.compile(r"^[A-Z][A-Z0-9_]+$")


def _is_operand_interesting(n):
    t = txt(n)
    return (n.type in ("decimal_integer_literal", "decimal_floating_point_literal")
            or CONST_RE.match(t) or (n.type == "method_invocation" and re.match(r".*\.(get|is)[A-Z]\w*$", t.split("(")[0])))


def _cond_is_rule(cond) -> bool:
    for n in walk(cond):
        if n.type == "binary_expression":
            op = n.child_by_field_name("operator")
            if op is not None and op.type in CMP_OPS:
                l, r = n.child_by_field_name("left"), n.child_by_field_name("right")
                if txt(l) == "null" or txt(r) == "null":
                    continue
                if _is_operand_interesting(l) or _is_operand_interesting(r):
                    return True
        if n.type == "method_invocation" and txt(n.child_by_field_name("name")) == "equals":
            obj = n.child_by_field_name("object")
            if obj is not None and obj.type == "string_literal":
                return True
    return False


def _outcome(cons):
    for n in walk(cons):
        if n.type == "return_statement":
            lits = [x for x in n.named_children if x.type == "string_literal"]
            if lits:
                return "returns " + txt(lits[0])
        if n.type == "throw_statement":
            return "throws " + txt(n.named_children[0])[:60]
        if n.type == "assignment_expression":
            rhs = n.child_by_field_name("right")
            if rhs is not None and (rhs.type in ("binary_expression", "decimal_integer_literal",
                                                 "decimal_floating_point_literal") or CONST_RE.match(txt(rhs))):
                return "computes " + txt(n)
    return None


def _lone_if(n):
    """The single if statement (with no else) that makes up a branch, or None."""
    if n is not None and n.type == "block":
        stmts = [s for s in n.named_children if s.type not in COMMENTS]
        n = stmts[0] if len(stmts) == 1 else None
    if n is not None and n.type == "if_statement" and n.child_by_field_name("alternative") is None:
        return n
    return None


def predicate_methods(c) -> dict:
    """Methods whose whole body is `return <condition>;` and whose condition is a rule condition:
    name -> (parameter names, condition node). Rules split across methods call these."""
    out = {}
    for m in c.methods:
        body = m.node.child_by_field_name("body") if m.node is not None else None
        stmts = [s for s in body.named_children if s.type not in COMMENTS] if body is not None else []
        if len(stmts) == 1 and stmts[0].type == "return_statement" and stmts[0].named_children:
            expr = stmts[0].named_children[0]
            if _cond_is_rule(expr):
                out[m.name] = (list(m.params), expr)
    return out


def _inline_predicates(cond, preds: dict) -> tuple[str, list]:
    """Condition text with calls to same-class predicate methods replaced by their conditions."""
    text, via = txt(cond), []
    for n in walk(cond):
        if n.type != "method_invocation":
            continue
        obj = n.child_by_field_name("object")
        if obj is not None and txt(obj) != "this":
            continue
        name = txt(n.child_by_field_name("name"))
        if name not in preds:
            continue
        params, expr = preds[name]
        args = [a for a in n.child_by_field_name("arguments").named_children if a.type not in COMMENTS]
        body = txt(expr)
        for p_, a in zip(params, args):
            body = re.sub(rf"\b{re.escape(p_)}\b", txt(a), body)
        text = text.replace(txt(n), f"({body})", 1)
        via.append(name)
    return text, via


def business_rules(pm: ProjectModel) -> list:
    rules = []
    for c in pm.classes.values():
        consts = {f: v for f, v in c.field_values.items() if "final" in c.field_mods[f] and v}
        preds = predicate_methods(c) if enabled("predicates") else {}
        for m in c.methods:
            merged = set()
            for n in walk(m.node):
                if n.type != "if_statement" or (n.start_byte, n.end_byte) in merged:
                    continue
                # nested ifs without else (IF a THEN IF b THEN x) are one rule: IF a && b THEN x
                chain, inner = [n], n
                while enabled("nested_ifs") and inner.child_by_field_name("alternative") is None:
                    nxt = _lone_if(inner.child_by_field_name("consequence"))
                    if nxt is None:
                        break
                    chain.append(nxt)
                    merged.add((nxt.start_byte, nxt.end_byte))
                    inner = nxt
                parts, via = [], []
                for x in chain:
                    t, v = _inline_predicates(x.child_by_field_name("condition"), preds)
                    parts.append(t.strip()[1:-1])
                    via += v
                if not (via or any(_cond_is_rule(x.child_by_field_name("condition")) for x in chain)):
                    continue
                outcome = _outcome(inner.child_by_field_name("consequence"))
                if outcome is None:
                    continue
                if len(parts) > 1:
                    parts = [f"({p_})" if "||" in p_ else p_ for p_ in parts]
                ctext = " && ".join(parts)
                resolved = ctext
                for k, v in consts.items():
                    resolved = re.sub(rf"\b{k}\b", v, resolved)
                alt = n.child_by_field_name("alternative")
                else_out = _outcome(alt) if alt is not None else None
                rules.append({"class": c.name, "method": m.name, "file": m.file,
                              "start_line": n.start_point[0] + 1, "end_line": n.end_point[0] + 1,
                              "condition": ctext, "condition_resolved": resolved, "then": outcome,
                              "else": else_out, "nested": len(chain) > 1, "via": via,
                              "statement": f"IF {resolved} THEN {outcome}" + (f" ELSE {else_out}" if else_out else "")})
    return rules


# ----------------------------------------------------------------------------
# dependencies / CVEs (offline table for the demo; OSV-Scanner in the full build)
# ----------------------------------------------------------------------------
CVE_DB = {(d["groupId"], d["artifactId"], d["version"]): d["cves"] for d in VULNERABLE_DEPS + [STRUTS_DEP]}


def dependency_cves(pm: ProjectModel) -> list:
    out = []
    for d in pm.pom.get("dependencies", []):
        cves = CVE_DB.get((d["groupId"], d["artifactId"], d["version"]), [])
        out.append({**d, "cves": [{"id": c, "severity": s} for c, s in cves]})
    return out


def code_security(pm: ProjectModel) -> list:
    """Semgrep-style code checks (subset). Full build: Semgrep p/java."""
    out = []
    for s in smells(pm):
        if s["type"] == "sql_concat":
            out.append({"rule": "CWE-89 SQL injection (string-built query)", "severity": "HIGH", **s})
    for c in pm.classes.values():
        for m in c.methods:
            for recv, name, line in m.calls:
                if name == "printStackTrace":
                    out.append({"rule": "CWE-209 stack trace exposed", "severity": "LOW", "class": c.name,
                                "file": m.file, "start_line": line, "end_line": line, "detail": m.name})
    return out


# ----------------------------------------------------------------------------
# risk score per class (Risk agent)
# ----------------------------------------------------------------------------
def risk_parts(row: dict) -> list[tuple[str, float]]:
    """The terms of a class's risk score, each with the words a reviewer reads (pipeline/feedback.py)."""
    return [(f"highest method complexity {row['max_cc']}", 0.4 * row["max_cc"]),
            (f"average complexity {row['sum_cc'] / max(row['methods'], 1):.1f}",
             0.2 * row["sum_cc"] / max(row["methods"], 1)),
            (f"{row['fan_in']} methods of other classes call it", 0.5 * row["fan_in"]),
            (f"it calls {row['fan_out']} methods of other classes", 0.3 * row["fan_out"]),
            (f"{row['smells']} code smells", 2.0 * row["smells"])]


def risk_ranking(pm: ProjectModel, g: nx.DiGraph, smell_list: list) -> list:
    smell_count = defaultdict(int)
    for s in smell_list:
        smell_count[s["class"]] += 1
    rows = []
    for c in pm.classes.values():
        keys = [m.key for m in c.methods]
        fan_in = len({u for k in keys if k in g for u in g.predecessors(k) if not u.startswith(c.name + ".")})
        fan_out = len({v for k in keys if k in g for v in g.successors(k) if not v.startswith(c.name + ".")})
        max_cc = max([m.cc for m in c.methods] or [1])
        sum_cc = sum(m.cc for m in c.methods)
        row = {"class": c.name, "file": c.file, "methods": len(keys), "max_cc": max_cc, "sum_cc": sum_cc,
               "fan_in": fan_in, "fan_out": fan_out, "smells": smell_count[c.name]}
        rows.append({**row, "risk": round(sum(points for _, points in risk_parts(row)), 2)})
    rows.sort(key=lambda r: -r["risk"])
    for r in rows:
        r["level"] = "HIGH" if r["risk"] >= 12 else "MEDIUM" if r["risk"] >= 6 else "LOW"
    return rows
