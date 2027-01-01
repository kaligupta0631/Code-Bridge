"""Ingestion: parse a Java project with tree-sitter into plain Python data.

Output (ProjectModel) is what every later agent reads: classes, fields, methods,
parameters, local variable types, call sites, object creations, annotations,
and per-method cyclomatic complexity.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

import tree_sitter_java as tsj
from tree_sitter import Language, Parser

JAVA = Language(tsj.language())
_PARSER = Parser(JAVA)

DECISION_NODES = {"if_statement", "for_statement", "enhanced_for_statement", "while_statement",
                  "do_statement", "catch_clause", "ternary_expression"}


def txt(n) -> str:
    return n.text.decode("utf8") if n is not None else ""


def base_type(t: str) -> str:
    t = re.sub(r"<.*>", "", t).replace("[]", "").strip()
    return t.split(".")[-1]


def walk(n):
    yield n
    for c in n.children:
        yield from walk(c)


def cyclomatic(body) -> int:
    """McCabe: 1 + decision points (branches, loops, catch, ternary, case labels, && and ||)."""
    if body is None:
        return 1
    cc = 1
    for n in walk(body):
        if n.type in DECISION_NODES:
            cc += 1
        elif n.type == "switch_label" and not any(c.type == "default" for c in n.children):
            cc += 1
        elif n.type == "binary_expression":
            op = n.child_by_field_name("operator")
            if op is not None and op.type in ("&&", "||"):
                cc += 1
    return cc


@dataclass
class MethodInfo:
    cls: str
    name: str
    file: str
    start: int
    end: int
    params: dict
    locals: dict
    annotations: list
    modifiers: str
    cc: int
    calls: list = field(default_factory=list)   # (receiver_text|None, name, line)
    news: list = field(default_factory=list)    # type names
    is_ctor: bool = False
    node: object = None

    @property
    def key(self):
        return f"{self.cls}.{self.name}"

    @property
    def loc(self):
        return self.end - self.start + 1


@dataclass
class ClassInfo:
    name: str
    file: str
    package: str
    start: int
    end: int
    superclass: str | None
    interfaces: list
    annotations: list
    fields: dict            # name -> type
    field_mods: dict        # name -> modifiers text
    field_values: dict      # name -> initializer text
    field_nodes: dict
    init_calls: list        # calls in field initializers
    init_news: list
    methods: list
    node: object = None
    init_blocks: list = field(default_factory=list)   # (static?, locals, calls, news) of field initializers and { } blocks

    @property
    def is_bean(self) -> bool:
        return self.package.endswith(".model") or "Serializable" in self.interfaces


@dataclass
class ProjectModel:
    root: Path
    classes: dict                       # name -> ClassInfo
    sources: dict                       # rel path -> text
    pom: dict = field(default_factory=dict)
    web_entry_classes: list = field(default_factory=list)
    struts_actions: list = field(default_factory=list)
    modules: list = field(default_factory=list)          # module folders of a multi-module project ("" = root)
    views: dict = field(default_factory=dict)            # rel path -> text of JSP / JSF / tag files (real projects)
    declared_classes: list = field(default_factory=list)  # classes named in web.xml, faces-config, beans.xml, ...

    def all_methods(self):
        for c in self.classes.values():
            yield from c.methods


def _annotations(mod_node):
    out = []
    if mod_node is None:
        return out
    for c in mod_node.children:
        if c.type in ("marker_annotation", "annotation"):
            out.append(txt(c.child_by_field_name("name")))
    return out


def _modifiers(n):
    for c in n.children:
        if c.type == "modifiers":
            return c
    return None


def _collect_calls(node, mi_calls, mi_news):
    for n in walk(node):
        if n.type == "method_invocation":
            obj = n.child_by_field_name("object")
            mi_calls.append((txt(obj) if obj is not None else None, txt(n.child_by_field_name("name")),
                             n.start_point[0] + 1))
        elif n.type == "object_creation_expression":
            mi_news.append(base_type(txt(n.child_by_field_name("type"))))


def _locals(body) -> dict:
    """Local variable -> type, loop variables included."""
    locs = {}
    for n in walk(body):
        if n.type == "local_variable_declaration":
            t = base_type(txt(n.child_by_field_name("type")))
            for d in n.children:
                if d.type == "variable_declarator":
                    locs[txt(d.child_by_field_name("name"))] = t
        elif n.type == "enhanced_for_statement":
            locs[txt(n.child_by_field_name("name"))] = base_type(txt(n.child_by_field_name("type")))
    return locs


def parse_file(path: Path, rel: str) -> list[ClassInfo]:
    src = path.read_bytes()
    tree = _PARSER.parse(src)
    root = tree.root_node
    pkg = ""
    for c in root.children:
        if c.type == "package_declaration":
            pkg = txt(c).replace("package", "").replace(";", "").strip()
    classes = []
    for cnode in [n for n in walk(root) if n.type in ("class_declaration", "interface_declaration")]:
        name = txt(cnode.child_by_field_name("name"))
        sc = cnode.child_by_field_name("superclass")
        itf = cnode.child_by_field_name("interfaces")
        ci = ClassInfo(name=name, file=rel, package=pkg, start=cnode.start_point[0] + 1,
                       end=cnode.end_point[0] + 1,
                       superclass=base_type(txt(sc).replace("extends", "")) if sc is not None else None,
                       interfaces=[base_type(txt(t)) for tl in itf.named_children if tl.type == "type_list"
                                   for t in tl.named_children] if itf else [],
                       annotations=_annotations(_modifiers(cnode)), fields={}, field_mods={}, field_values={},
                       field_nodes={}, init_calls=[], init_news=[], methods=[], node=cnode)
        body = cnode.child_by_field_name("body")
        for mem in body.named_children:
            if mem.type == "field_declaration":
                ftype = base_type(txt(mem.child_by_field_name("type")))
                mods = txt(_modifiers(mem))
                for d in mem.children:
                    if d.type == "variable_declarator":
                        fname = txt(d.child_by_field_name("name"))
                        ci.fields[fname] = ftype
                        ci.field_mods[fname] = mods
                        ci.field_nodes[fname] = mem
                        val = d.child_by_field_name("value")
                        ci.field_values[fname] = txt(val)
                        if val is not None:
                            _collect_calls(val, ci.init_calls, ci.init_news)
                            calls, news = [], []
                            _collect_calls(val, calls, news)
                            ci.init_blocks.append(("static" in mods.split(), {}, calls, news))
            elif mem.type in ("static_initializer", "block"):
                calls, news = [], []
                _collect_calls(mem, calls, news)
                ci.init_blocks.append((mem.type == "static_initializer", _locals(mem), calls, news))
            elif mem.type in ("method_declaration", "constructor_declaration"):
                is_ctor = mem.type == "constructor_declaration"
                mname = txt(mem.child_by_field_name("name"))
                params = {}
                for p in walk(mem.child_by_field_name("parameters")):
                    if p.type == "formal_parameter":
                        params[txt(p.child_by_field_name("name"))] = base_type(txt(p.child_by_field_name("type")))
                mbody = mem.child_by_field_name("body")
                locs = _locals(mbody) if mbody is not None else {}
                mods = _modifiers(mem)
                mi = MethodInfo(cls=name, name=mname, file=rel, start=mem.start_point[0] + 1,
                                end=mem.end_point[0] + 1, params=params, locals=locs,
                                annotations=_annotations(mods), modifiers=txt(mods), cc=cyclomatic(mbody),
                                is_ctor=is_ctor, node=mem)
                if mbody is not None:
                    _collect_calls(mbody, mi.calls, mi.news)
                ci.methods.append(mi)
        classes.append(ci)
    return classes


def _xml_strip_ns(tree):
    for el in tree.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return tree


def parse_pom(path: Path) -> dict:
    if not path.exists():
        return {"dependencies": [], "parent": None}
    root = _xml_strip_ns(ET.parse(path)).getroot()
    deps = []
    for d in root.iter("dependency"):
        g = lambda k: (d.findtext(k) or "").strip()
        deps.append({"groupId": g("groupId"), "artifactId": g("artifactId"), "version": g("version"),
                     "scope": g("scope") or "compile"})
    par = root.find("parent")
    parent = None
    if par is not None:
        parent = {"groupId": par.findtext("groupId"), "artifactId": par.findtext("artifactId"),
                  "version": par.findtext("version")}
    java = root.findtext("properties/maven.compiler.source") or root.findtext("properties/java.version")
    return {"dependencies": deps, "parent": parent, "java_version": java,
            "packaging": root.findtext("packaging") or "jar"}


VIEW_SUFFIXES = (".jsp", ".jspf", ".jspx", ".xhtml", ".tag")
DESCRIPTOR_TAGS = ("listener-class", "filter-class", "managed-bean-class", "converter-class", "validator-class",
                   "class", "phase-listener", "el-resolver", "action-listener")


def modules(root: Path) -> list[str]:
    """Folders holding a Maven module's sources: the root for a generated project, every module with
    src/main/java for a multi-module real project (FR-T8)."""
    if (root / "src/main/java").is_dir():
        return [""]
    found = [p.parents[2].relative_to(root).as_posix() for p in root.rglob("src/main/java")
             if p.is_dir() and "target" not in p.parts]
    return sorted(found)


def _merge_poms(root: Path, mods: list[str]) -> dict:
    pom = parse_pom(root / "pom.xml")
    if mods == [""]:
        return pom
    seen = {(d["groupId"], d["artifactId"]): d for d in pom.get("dependencies", [])}
    for m in mods:
        sub = parse_pom(root / m / "pom.xml")
        pom["java_version"] = pom.get("java_version") or sub.get("java_version")
        for d in sub.get("dependencies", []):
            k = (d["groupId"], d["artifactId"])
            if k not in seen or (d["version"] and not seen[k]["version"]):
                seen[k] = d
    pom["dependencies"] = list(seen.values())
    return pom


def ingest(project_dir: str | Path) -> ProjectModel:
    root = Path(project_dir)
    mods = modules(root)
    classes, sources = {}, {}
    for mod in mods:
        for p in sorted((root / mod / "src/main/java").rglob("*.java")):
            rel = p.relative_to(root).as_posix()
            sources[rel] = p.read_text(encoding="utf-8", errors="replace")
            for c in parse_file(p, rel):
                if c.name in classes and classes[c.name].file != rel:   # nested classes of the same name
                    c.name = f"{p.stem}${c.name}"
                    for m in c.methods:
                        m.cls = c.name
                classes[c.name] = c
    pm = ProjectModel(root=root, classes=classes, sources=sources, pom=_merge_poms(root, mods), modules=mods)
    for mod in mods:
        webapp = root / mod / "src/main/webapp"
        webxml = webapp / "WEB-INF/web.xml"
        if webxml.exists():
            wx = _xml_strip_ns(ET.parse(webxml)).getroot()
            pm.web_entry_classes += [base_type(s.text.strip()) for s in wx.iter("servlet-class")]
        sc = webapp / "WEB-INF/struts-config.xml"
        if sc.exists():
            sx = ET.parse(sc).getroot()
            pm.struts_actions += [(a.get("path"), base_type(a.get("type"))) for a in sx.iter("action")]
        if mod == "" and (root / "ground_truth.json").exists():
            continue   # generated projects: views and descriptors carry no code references
        if webapp.is_dir():
            for p in sorted(webapp.rglob("*")):
                if p.suffix in VIEW_SUFFIXES and p.is_file():
                    pm.views[p.relative_to(root).as_posix()] = p.read_text(encoding="utf-8", errors="replace")
        for x in sorted((root / mod / "src/main").rglob("*.xml")):
            if x.name in ("web.xml", "faces-config.xml", "beans.xml", "persistence.xml", "ejb-jar.xml"):
                try:
                    tree = _xml_strip_ns(ET.parse(x)).getroot()
                except ET.ParseError:
                    continue
                pm.declared_classes += [base_type(e.text.strip()) for t in DESCRIPTOR_TAGS
                                        for e in tree.iter(t) if e.text and e.text.strip()]
    return pm
