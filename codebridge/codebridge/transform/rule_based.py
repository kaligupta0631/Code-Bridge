"""Rule-based legacy -> Spring Boot 3 transformer (the deterministic fallback).

The Code Transformation agent calls `transform_project`. For each web, service
and DAO class it first asks the trained model (if one is installed, see
model_transformer.py, which works on the class header and methods separately)
and falls back to these rules when the model's draft does not parse. The
pipeline then compiles the project and puts the rules' version back for any
model-drafted class that does not compile (model_transformer.compile_check).

Rules applied (each one is logged so the reviewer sees why a line changed):
  T1  remove dead methods / dead branches / dead classes approved at Gate 1
  T2  HttpServlet doGet/doPost         -> @RestController @GetMapping/@PostMapping
  T3  Struts 1 Action.execute          -> @RestController @RequestMapping
  T4  JAX-RS @Path/@GET/@QueryParam    -> Spring MVC annotations
  T5  request.getParameter("x")        -> @RequestParam method parameter
  T6  PrintWriter out.print(x); return -> return x;
  T7  field = new X()                  -> constructor injection
  T8  DAO DbUtil.getConnection()       -> injected DataSource, @Repository
  T9  service class                    -> @Service
  T10 pom.xml                          -> spring-boot-starter-parent 3.x, vulnerable libs dropped
  T11 JUnit 4 characterization tests   -> JUnit 5
  T12 JDBC inside a servlet/action     -> DataSource injected into the controller
  T13 Iface f = new Impl() in a web class -> kept as a plain field (Impl is not a Spring bean)
  T25 Statement + "... '" + x + "'" query -> PreparedStatement with bound parameters (FR-T4)
  T26 static Map CACHE = new HashMap() in a bean -> injected thread-safe <Class>State (FR-T5, shared_state.py)

T25 and T26 run after the engine is chosen, on the rules' class and on the model's draft alike, so they
are not part of the model's units: `transform_project(..., post_rules=False)` gives the output the model
was trained on (training/export_pairs.py uses it).
"""
from __future__ import annotations

import difflib
import re
import shutil
from pathlib import Path

from ..analysis.javaparse import _PARSER, txt, walk
from .members import MODEL_LAYERS, class_name
from .shared_state import inject_shared_state

SPRING_BOOT_VERSION = "3.3.5"


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
def remove_spans(text: str, spans: list[tuple[int, int]]) -> str:
    lines = text.split("\n")
    kill = set()
    for s, e in spans:
        kill.update(range(s - 1, e))
        if s - 2 >= 0 and not lines[s - 2].strip():  # eat one blank line before
            kill.add(s - 2)
    return "\n".join(l for i, l in enumerate(lines) if i not in kill)


def parse(text: str):
    return _PARSER.parse(text.encode()).root_node


def class_node(root):
    for n in walk(root):
        if n.type == "class_declaration":
            return n
    return None


def body_lines(method_node) -> list[str]:
    body = method_node.child_by_field_name("body")
    lines = txt(body).strip()[1:-1].split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def project_field_injections(cnode, project_classes):
    """private X x = new X();  -> (type, name) for constructor injection (T7). A field whose declared
    type is a supertype of what it creates (AuditSink a = new ConsoleAuditSink()) is not injected:
    the implementation is not a bean, so see kept_fields (T13)."""
    inj = []
    for mem in cnode.child_by_field_name("body").named_children:
        if mem.type == "field_declaration":
            t = txt(mem.child_by_field_name("type"))
            for d in mem.children:
                if d.type == "variable_declarator":
                    val = txt(d.child_by_field_name("value"))
                    if t in project_classes and re.fullmatch(rf"new {re.escape(t)}\(\)", val):
                        inj.append((t, txt(d.child_by_field_name("name"))))
    return inj


def kept_fields(cnode, project_classes, cls, log) -> list[str]:
    """T13: Iface f = new Impl(); stays a plain field of the controller, as written."""
    out = []
    for mem in cnode.child_by_field_name("body").named_children:
        if mem.type != "field_declaration":
            continue
        t = txt(mem.child_by_field_name("type"))
        for d in mem.children:
            if d.type == "variable_declarator":
                val = txt(d.child_by_field_name("value"))
                if t in project_classes and val.startswith("new ") and val != f"new {t}()":
                    out.append("    " + txt(mem))
                    log.append(f"{cls}: T13 {t} {txt(d.child_by_field_name('name'))} kept as a plain field "
                               f"({val[4:].split('(')[0]} is not a Spring bean)")
    return out


def ctor_block(cls, inj):
    if not inj:
        return []
    fields = [f"    private final {t} {n};" for t, n in inj]
    args = ", ".join(f"{t} {n}" for t, n in inj)
    assigns = [f"        this.{n} = {n};" for _, n in inj]
    return fields + ["", f"    public {cls}({args}) {{"] + assigns + ["    }"]


PARAM_DECL = re.compile(r'^\s*String\s+(\w+)\s*=\s*request\.getParameter\("(\w+)"\);\s*$')
PARAM_INLINE = re.compile(r'request\.getParameter\("(\w+)"\)')
PRINT = re.compile(r"^(\s*)out\.print(?:ln)?\((.*)\);\s*$")
DROP = re.compile(r"^\s*(response\.setContentType\(.*\);|PrintWriter out = response\.getWriter\(\);)\s*$")


def rewrite_servlet_body(lines: list[str]):
    """T5 + T6. Returns (new_lines, request_params[(http_name, java_name)])."""
    params, out = [], []
    lines = [l for l in lines if not DROP.match(l)]
    i = 0
    while i < len(lines):
        l = lines[i]
        m = PARAM_DECL.match(l)
        if m:
            params.append((m.group(2), m.group(1)))
            i += 1
            continue
        for http in PARAM_INLINE.findall(l):
            jn = f"{http}Param"
            if (http, jn) not in params:
                params.append((http, jn))
        l = PARAM_INLINE.sub(lambda mm: f"{mm.group(1)}Param", l)
        pm = PRINT.match(l)
        if pm:
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            nxt = lines[j].strip() if j < len(lines) else ""
            if nxt in ("return;", "return null;"):
                out.append(f"{pm.group(1)}return {pm.group(2)};")
                i = j + 1
                continue
            if j >= len(lines):  # last statement of the method
                out.append(f"{pm.group(1)}return {pm.group(2)};")
                i += 1
                continue
        out.append(l)
        i += 1
    return out, params


def req_param_sig(params):
    return ", ".join(f'@RequestParam(value = "{h}", required = false) String {j}' for h, j in params)


# ----------------------------------------------------------------------------
# class-level transforms
# ----------------------------------------------------------------------------
def inject_web_datasource(text, cls, inj, imports, log):
    """T12: a servlet/action that opens JDBC connections itself gets the container's DataSource
    through its constructor, instead of the static DbUtil.getConnection()."""
    if "DbUtil.getConnection()" not in text:
        return text
    inj.append(("DataSource", "dataSource"))
    imports.append("import javax.sql.DataSource;")
    log.append(f"{cls}: T12 JDBC in web layer -> injected DataSource")
    return text.replace("DbUtil.getConnection()", "dataSource.getConnection()")


def to_controller_from_servlet_or_action(text, pkg, cls, path, style, project_classes, log):
    root = parse(text)
    cn = class_node(root)
    new_cls = re.sub(r"(Servlet|Action)$", "", cls) + "Controller"
    inj = project_field_injections(cn, project_classes)
    methods = []
    for mem in cn.child_by_field_name("body").named_children:
        if mem.type != "method_declaration":
            continue
        name = txt(mem.child_by_field_name("name"))
        if style == "servlet" and name == "doGet":
            ann, new_name = "@GetMapping(produces = \"text/plain\")", "handleGet"
        elif style == "servlet" and name == "doPost":
            ann, new_name = "@PostMapping(produces = \"text/plain\")", "handlePost"
        elif style == "struts" and name == "execute":
            ann, new_name = "@RequestMapping(produces = \"text/plain\")", "handle"
        else:
            methods.append(["    " + txt(mem)])
            continue
        lines, params = rewrite_servlet_body(body_lines(mem))
        methods.append([f"    {ann}", f"    public String {new_name}({req_param_sig(params)}) {{"] +
                       [l for l in lines if l.strip() or True] + ["    }"])
        log.append(f"{cls}.{name} -> {new_cls}.{new_name}: T{2 if style == 'servlet' else 3}, T5, T6")
    if inj:
        log.append(f"{cls}: T7 constructor injection of {', '.join(t for t, _ in inj)}")
    imports = [l for l in text.split("\n") if l.startswith("import ") and
               not re.search(r"javax\.servlet|org\.apache\.struts|java\.io\.(IOException|PrintWriter)", l)]
    imports += ["import org.springframework.web.bind.annotation.GetMapping;",
                "import org.springframework.web.bind.annotation.PostMapping;",
                "import org.springframework.web.bind.annotation.RequestMapping;",
                "import org.springframework.web.bind.annotation.RequestParam;",
                "import org.springframework.web.bind.annotation.RestController;"]
    body = "\n".join(l for m in methods for l in [""] + m)
    body = inject_web_datasource(body, cls, inj, imports, log)
    out = [f"package {pkg};", ""] + sorted(set(imports)) + ["", "@RestController", f'@RequestMapping("/{path}")',
                                                          f"public class {new_cls} {{", ""]
    out += kept_fields(cn, project_classes, cls, log) + ([""] if inj else [])
    out += ctor_block(new_cls, inj)
    out += [body, "}", ""]
    return new_cls, _clean("\n".join(out))


def to_controller_from_jaxrs(text, pkg, cls, project_classes, log):
    root = parse(text)
    cn = class_node(root)
    new_cls = re.sub(r"Resource$", "", cls) + "Controller"
    inj = project_field_injections(cn, project_classes)
    cls_path = ""
    mods = [c for c in cn.children if c.type == "modifiers"]
    for a in walk(mods[0]) if mods else []:
        if a.type == "annotation" and txt(a.child_by_field_name("name")) == "Path":
            cls_path = txt(a.child_by_field_name("arguments")).strip("()")
    methods = []
    for mem in cn.child_by_field_name("body").named_children:
        if mem.type != "method_declaration":
            continue
        verb, mpath, produces = None, None, None
        mmods = [c for c in mem.children if c.type == "modifiers"]
        for a in (mmods[0].children if mmods else []):
            if a.type in ("marker_annotation", "annotation"):
                an = txt(a.child_by_field_name("name"))
                arg = txt(a.child_by_field_name("arguments")).strip("()") if a.type == "annotation" else None
                if an in ("GET", "POST", "PUT", "DELETE"):
                    verb = an
                elif an == "Path":
                    mpath = arg
                elif an == "Produces":
                    produces = arg
        sig_src = txt(mem)
        pub = sig_src.index("public")
        head = sig_src[pub:sig_src.index("{", pub)].strip()
        head = re.sub(r'@PathParam\(("[^"]+")\)', r"@PathVariable(\1)", head)
        head = re.sub(r'@QueryParam\(("[^"]+")\)', r"@RequestParam(value = \1, required = false)", head)
        parts = []
        if mpath:
            parts.append(f"value = {mpath}")
        if produces:
            parts.append(f"produces = {produces}")
        ann = f"@{(verb or 'Request').capitalize()}Mapping" + (f"({', '.join(parts)})" if parts else "")
        body = body_lines(mem)
        methods.append([f"    {ann}", f"    {head} {{"] + body + ["    }"])
        log.append(f"{cls}.{txt(mem.child_by_field_name('name'))} -> {new_cls}: T4")
    if inj:
        log.append(f"{cls}: T7 constructor injection of {', '.join(t for t, _ in inj)}")
    imports = [l for l in text.split("\n") if l.startswith("import ") and "javax.ws.rs" not in l]
    imports += [f"import org.springframework.web.bind.annotation.{a};" for a in
                ("DeleteMapping", "GetMapping", "PostMapping", "PutMapping", "PathVariable", "RequestMapping",
                 "RequestParam", "RestController")]
    out = [f"package {pkg};", ""] + sorted(set(imports)) + ["", "@RestController",
                                                          f"@RequestMapping({cls_path})", f"public class {new_cls} {{", ""]
    out += kept_fields(cn, project_classes, cls, log) + ([""] if inj else [])
    out += ctor_block(new_cls, inj)
    for m in methods:
        out += [""] + m
    out += ["}", ""]
    return new_cls, _clean("\n".join(out))


def annotate_class(text, annotation, import_line):
    text = re.sub(r"^(public class )", f"{annotation}\n\\1", text, count=1, flags=re.M)
    return re.sub(r"^(package [^;]+;\n)", f"\\1\n{import_line}", text, count=1, flags=re.M)


def to_repository(text, cls, log):
    if "DbUtil.getConnection()" not in text:
        return annotate_class(text, "@Repository", "import org.springframework.stereotype.Repository;\n")
    text = text.replace("DbUtil.getConnection()", "dataSource.getConnection()")
    text = re.sub(r"(public class \w+ \{\n)",
                  f"\\1\n    private final DataSource dataSource;\n\n    public {cls}(DataSource dataSource) {{\n"
                  f"        this.dataSource = dataSource;\n    }}\n", text, count=1)
    text = annotate_class(text, "@Repository",
                          "import javax.sql.DataSource;\nimport org.springframework.stereotype.Repository;\n")
    log.append(f"{cls}: T8 DataSource injection, @Repository")
    return text


_CONCAT_QUERY = re.compile(
    r"^(?P<ind>[ \t]*)Statement (?P<st>\w+) = (?P<conn>[\w.]+)\.createStatement\(\);\n"
    r"(?P<ind2>[ \t]*)(?P<lhs>[^\n;]*?)(?P=st)\.(?P<op>executeQuery|executeUpdate|execute)\((?P<arg>[^\n]*)\);[ \t]*$",
    re.M)


def _concat_parts(expr: str) -> list[tuple[str, str]] | None:
    """`"a '" + x + "'"` -> [("lit", "a '"), ("expr", "x"), ("lit", "'")]; None if it is not a plain
    concatenation of string literals and expressions."""
    parts, i, n = [], 0, len(expr)
    while True:
        while i < n and expr[i] in " \t":
            i += 1
        if i >= n:
            return None
        if expr[i] == '"':
            j = i + 1
            while j < n and expr[j] != '"':
                j += 2 if expr[j] == "\\" else 1
            if j >= n:
                return None
            parts.append(("lit", expr[i + 1:j]))
            i = j + 1
        else:
            j, depth = i, 0
            while j < n and not (depth == 0 and expr[j] == "+"):
                if expr[j] in "\"'":
                    return None
                depth += {"(": 1, ")": -1}.get(expr[j], 0)
                j += 1
            if depth or not expr[i:j].strip():
                return None
            parts.append(("expr", expr[i:j].strip()))
            i = j
        while i < n and expr[i] in " \t":
            i += 1
        if i >= n:
            return parts
        if expr[i] != "+":
            return None
        i += 1


def _bound_query(arg: str) -> tuple[str, list[str]] | None:
    """The SQL with `?` for every quoted value, and the bound expressions; None if any value is not
    written as '" + value + "' (an unquoted value may be a number, a column or SQL text: left alone)."""
    parts = _concat_parts(arg)
    if not parts or not any(k == "expr" for k, _ in parts):
        return None
    sql, binds, strip_next = "", [], False
    for idx, (kind, val) in enumerate(parts):
        if kind == "lit":
            if strip_next:
                if not val.startswith("'"):
                    return None
                val, strip_next = val[1:], False
            sql += val
            continue
        nxt = parts[idx + 1] if idx + 1 < len(parts) else None
        if not sql.endswith("'") or nxt is None or nxt[0] != "lit" or not nxt[1].startswith("'"):
            return None
        sql, strip_next = sql[:-1] + "?", True
        binds.append(val)
    return sql, binds


def bind_sql_parameters(text: str, cls: str, log: list) -> str:
    """T25 (FR-T4): a Statement whose query is built by concatenating quoted values becomes a
    PreparedStatement with one bound parameter per value. Only when the statement is used once in its
    method (the line right after it is created)."""
    data = text.encode()
    root = _PARSER.parse(data).root_node
    kinds = ("method_declaration", "constructor_declaration")

    def nested(m):
        a = m.parent
        while a is not None and a.type not in kinds:
            a = a.parent
        return a is not None

    methods = [m for m in walk(root) if m.type in kinds and not nested(m)]
    count = 0
    for m in sorted(methods, key=lambda m: m.start_byte, reverse=True):
        body = data[m.start_byte:m.end_byte].decode()

        def fix(mt):
            nonlocal count
            st = mt["st"]
            if len(re.findall(rf"\b{st}\b", body)) != 2:   # declared and used once
                return mt.group(0)
            bound = _bound_query(mt["arg"])
            if bound is None:
                return mt.group(0)
            sql, binds = bound
            count += 1
            lines = [f'{mt["ind"]}PreparedStatement {st} = {mt["conn"]}.prepareStatement("{sql}");']
            lines += [f'{mt["ind"]}{st}.setString({i}, {b});' for i, b in enumerate(binds, 1)]
            lines.append(f'{mt["ind2"]}{mt["lhs"]}{st}.{mt["op"]}();')
            return "\n".join(lines)

        new = _CONCAT_QUERY.sub(fix, body)
        if new != body:
            data = data[:m.start_byte] + new.encode() + data[m.end_byte:]
    if not count:
        return text
    text = data.decode()
    if "import java.sql.PreparedStatement;" not in text:
        text = re.sub(r"^(package [^;]+;\n)", "\\1\nimport java.sql.PreparedStatement;", text, count=1, flags=re.M)
    rest = re.sub(r"^import [^\n]*\n", "", text, flags=re.M)
    if not re.search(r"(?<![\w.])Statement\b", rest):
        text = text.replace("import java.sql.Statement;\n", "")
    log.append(f"{cls}: T25 {count} string-built SQL quer{'y' if count == 1 else 'ies'} -> PreparedStatement "
               f"with bound parameters")
    return text


def _clean(s):
    return re.sub(r"\n{3,}", "\n\n", s)


def junit5(text):
    return (text.replace("import static org.junit.Assert.assertEquals;",
                         "import static org.junit.jupiter.api.Assertions.assertEquals;")
                .replace("import org.junit.Test;", "import org.junit.jupiter.api.Test;"))


def spring_pom(meta, legacy_pom):
    dom = meta["domain"]
    group = ".".join(meta["package"].split(".")[:2])
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
         xsi:schemaLocation="http://maven.apache.org/POM/4.0.0 https://maven.apache.org/xsd/maven-4.0.0.xsd">
    <modelVersion>4.0.0</modelVersion>
    <parent>
        <groupId>org.springframework.boot</groupId>
        <artifactId>spring-boot-starter-parent</artifactId>
        <version>{SPRING_BOOT_VERSION}</version>
        <relativePath/>
    </parent>
    <groupId>{group}</groupId>
    <artifactId>{dom}-modern</artifactId>
    <version>2.0.0-SNAPSHOT</version>

    <properties>
        <java.version>17</java.version>
    </properties>

    <dependencies>
        <dependency>
            <groupId>org.springframework.boot</groupId>
            <artifactId>spring-boot-starter-web</artifactId>
        </dependency>
        <dependency>
            <groupId>org.springframework.boot</groupId>
            <artifactId>spring-boot-starter-jdbc</artifactId>
        </dependency>
        <dependency>
            <groupId>com.h2database</groupId>
            <artifactId>h2</artifactId>
            <scope>runtime</scope>
        </dependency>
        <dependency>
            <groupId>org.springframework.boot</groupId>
            <artifactId>spring-boot-starter-test</artifactId>
            <scope>test</scope>
        </dependency>
    </dependencies>

    <build>
        <plugins>
            <plugin>
                <groupId>org.springframework.boot</groupId>
                <artifactId>spring-boot-maven-plugin</artifactId>
            </plugin>
        </plugins>
    </build>
</project>
"""


# ----------------------------------------------------------------------------
# project transform
# ----------------------------------------------------------------------------
def apply_rules(layer, text, cls, pkg, e, project_classes, log) -> tuple[str, str]:
    """The rules for one class (after T1): returns (new class name, new text)."""
    if layer == "web":
        if e["web_style"] == "jaxrs":
            return to_controller_from_jaxrs(text, f"{pkg}.web", cls, project_classes, log)
        return to_controller_from_servlet_or_action(text, f"{pkg}.web", cls, e["path"], e["web_style"],
                                                    project_classes, log)
    if layer == "service":
        log.append(f"{cls}: T9 @Service")
        return cls, annotate_class(text, "@Service", "import org.springframework.stereotype.Service;\n")
    if layer == "dao":
        return cls, to_repository(text, cls, log)
    return cls, text


def transform_project(legacy_dir, out_dir, analysis: dict, meta: dict, approved_dead: bool = True,
                      model=None, strict: bool = True, post_rules: bool = True) -> dict:
    legacy_dir, out_dir = Path(legacy_dir), Path(out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    pkg = meta["package"]
    pkg_path = pkg.replace(".", "/")
    project_classes = {c["name"] for c in analysis["classes"]}
    styles = {e["name"]: e for e in meta["entities"]}
    log, diffs, file_map = [], [], {}
    model_stats = {"model_used": 0, "fallback": 0, "reasons": {}, "units": 0, "seconds": 0.0}
    inputs, fallbacks = {}, {}

    dead_cls = {d["class"] for d in analysis["dead_code"]["dead_classes"]} if approved_dead else set()
    spans_by_file = {}
    if approved_dead:
        for d in analysis["dead_code"]["dead_methods"]:
            if d["class"] not in dead_cls:
                spans_by_file.setdefault(d["file"], []).append((d["start_line"], d["end_line"]))
        for d in analysis["dead_code"]["dead_branches"]:
            spans_by_file.setdefault(d["file"], []).append((d["start_line"], d["end_line"]))

    sources = {c["file"]: (legacy_dir / c["file"]).read_text() for c in analysis["classes"]}

    def used_elsewhere(cls, field):
        return any(re.search(rf"\b{cls}\s*\.\s*{field}\b", s) for f, s in sources.items()
                   if not f.endswith(f"/{cls}.java"))

    def after_engine(text, cls, rule_log):
        """T25 and T26: returns the class and its new state component, if it needed one."""
        if not post_rules:
            return text, None
        text = bind_sql_parameters(text, cls, rule_log)
        if f"{cls}State" in project_classes:
            return text, None
        return inject_shared_state(text, cls, rule_log, used_elsewhere)

    for c in analysis["classes"]:
        rel = c["file"]
        src = sources[rel]
        cls = c["name"]
        if cls in dead_cls:
            log.append(f"{cls}: T1 removed (no path from any entry point)")
            continue
        text = src
        if rel in spans_by_file:
            text = remove_spans(text, spans_by_file[rel])
            log.append(f"{cls}: T1 removed {len(spans_by_file[rel])} dead method(s)/branch(es)")
        sub = rel.split(pkg_path + "/", 1)[1]
        layer = sub.split("/")[0]
        inputs[rel] = text
        ent = re.sub(r"(Servlet|Action|Resource)$", "", cls)
        e = styles.get(ent, {"web_style": "servlet", "path": ent.lower()})
        rule_log = []
        new_name, text = apply_rules(layer, text, cls, pkg, e, project_classes, rule_log)
        text = _clean(text)
        text, state = after_engine(text, cls, rule_log)
        if model is not None and layer in MODEL_LAYERS:
            path = e["path"] if layer == "web" and e["web_style"] != "jaxrs" else None
            draft, info = model.migrate_class(layer, inputs[rel], path=path, strict=strict)
            if not strict and info.get("reason"):       # model only: kept anyway, counted as not clean
                model_stats["reasons"][info["reason"]] = model_stats["reasons"].get(info["reason"], 0) + 1
            model_stats["units"] += info.get("units", 0)
            model_stats["seconds"] = round(model_stats["seconds"] + info.get("seconds", 0.0), 2)
            draft_rel = rel.rsplit("/", 1)[0] + f"/{class_name(draft)}.java" if draft else None
            if draft and draft_rel in file_map.values():
                draft, info["reason"] = None, "class name clash"
            if draft:
                model_stats["model_used"] += 1
                fallbacks[draft_rel] = {"legacy": rel, "rule_rel": rel.rsplit("/", 1)[0] + f"/{new_name}.java",
                                        "text": text, "log": rule_log}
                new_name, text = class_name(draft), _clean(draft)
                rule_log = [f"{cls}: drafted by the model ({info.get('units', 0)} units), parses"]
                text, draft_state = after_engine(text, cls, rule_log)
                state = state or draft_state        # the rules' version may come back: it needs its state class
            else:
                model_stats["fallback"] += 1
                why = info.get("reason", "rejected")
                model_stats["reasons"][why] = model_stats["reasons"].get(why, 0) + 1
                rule_log.insert(0, f"{cls}: model draft rejected ({why}), rules used")
        log += rule_log
        new_rel = rel.rsplit("/", 1)[0] + f"/{new_name}.java"
        p = out_dir / new_rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        file_map[rel] = new_rel
        if text != src:
            diffs.append({"legacy": rel, "modern": new_rel, "diff": "".join(difflib.unified_diff(
                src.splitlines(True), text.splitlines(True), fromfile=f"legacy/{rel}", tofile=f"modern/{new_rel}"))})
        if state:
            state_rel = rel.rsplit("/", 1)[0] + f"/{cls}State.java"
            (out_dir / state_rel).write_text(state)
            diffs.append({"legacy": rel, "modern": state_rel, "diff": "".join(difflib.unified_diff(
                [], state.splitlines(True), fromfile="/dev/null", tofile=f"modern/{state_rel}"))})

    app = out_dir / f"src/main/java/{pkg_path}/Application.java"
    app.write_text(f"""package {pkg};

import org.springframework.boot.SpringApplication;
import org.springframework.boot.autoconfigure.SpringBootApplication;

@SpringBootApplication
public class Application {{

    public static void main(String[] args) {{
        SpringApplication.run(Application.class, args);
    }}
}}
""")
    res = out_dir / "src/main/resources"
    res.mkdir(parents=True, exist_ok=True)
    if (legacy_dir / "src/main/resources/schema.sql").exists():
        shutil.copy(legacy_dir / "src/main/resources/schema.sql", res / "schema.sql")
    (res / "application.properties").write_text(
        f"spring.application.name={meta['domain']}-modern\n"
        "spring.datasource.url=jdbc:h2:mem:legacy;MODE=MySQL;DB_CLOSE_DELAY=-1\n"
        "spring.datasource.username=sa\nspring.datasource.password=\nspring.sql.init.mode=always\n")
    (out_dir / "pom.xml").write_text(spring_pom(meta, legacy_dir / "pom.xml"))
    log.append("pom.xml: T10 Spring Boot " + SPRING_BOOT_VERSION + ", Java 17, legacy libraries dropped")

    for t in (legacy_dir / "src/test/java").rglob("*.java"):
        rel = t.relative_to(legacy_dir)
        p = out_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(junit5(t.read_text()))
    log.append("tests: T11 characterization tests carried over as JUnit 5")
    test_pkg = out_dir / f"src/test/java/{pkg_path}"
    test_pkg.mkdir(parents=True, exist_ok=True)
    (test_pkg / "ApplicationContextTest.java").write_text(f"""package {pkg};

import org.junit.jupiter.api.Test;
import org.springframework.boot.test.context.SpringBootTest;

@SpringBootTest
class ApplicationContextTest {{

    @Test
    void contextLoads() {{
    }}
}}
""")
    # inputs: each class after T1, as the model sees it (used by training/export_pairs.py).
    # fallbacks: the rules' version of each model-drafted class, for the compile check. Neither is
    # JSON state: the pipeline keeps only log, diffs, file_map and model.
    return {"log": log, "diffs": diffs, "file_map": file_map, "model": model_stats, "inputs": inputs,
            "fallbacks": fallbacks}
