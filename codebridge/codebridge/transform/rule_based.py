"""Rule-based legacy -> Spring Boot 3 transformer (the deterministic fallback).

The Code Transformation agent calls `transform_project`. For each class it
first asks the trained model (if one is installed, see model_transformer.py)
and falls back to these rules when the model's output does not parse.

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
"""
from __future__ import annotations

import difflib
import re
import shutil
from pathlib import Path

from ..analysis.javaparse import _PARSER, txt, walk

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
def transform_project(legacy_dir, out_dir, analysis: dict, meta: dict, approved_dead: bool = True,
                      model=None) -> dict:
    legacy_dir, out_dir = Path(legacy_dir), Path(out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    pkg = meta["package"]
    pkg_path = pkg.replace(".", "/")
    project_classes = {c["name"] for c in analysis["classes"]}
    styles = {e["name"]: e for e in meta["entities"]}
    log, diffs, file_map, model_stats = [], [], {}, {"model_used": 0, "fallback": 0}

    dead_cls = {d["class"] for d in analysis["dead_code"]["dead_classes"]} if approved_dead else set()
    spans_by_file = {}
    if approved_dead:
        for d in analysis["dead_code"]["dead_methods"]:
            if d["class"] not in dead_cls:
                spans_by_file.setdefault(d["file"], []).append((d["start_line"], d["end_line"]))
        for d in analysis["dead_code"]["dead_branches"]:
            spans_by_file.setdefault(d["file"], []).append((d["start_line"], d["end_line"]))

    for c in analysis["classes"]:
        rel = c["file"]
        src = (legacy_dir / rel).read_text()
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
        new_name = cls
        drafted = None
        if model is not None:
            drafted = model.try_transform(layer, text)
            model_stats["model_used" if drafted else "fallback"] += 1
        if drafted:
            text = drafted
        elif layer == "web":
            ent = re.sub(r"(Servlet|Action|Resource)$", "", cls)
            e = styles.get(ent, {"web_style": "servlet", "path": ent.lower()})
            if e["web_style"] == "jaxrs":
                new_name, text = to_controller_from_jaxrs(text, f"{pkg}.web", cls, project_classes, log)
            else:
                new_name, text = to_controller_from_servlet_or_action(text, f"{pkg}.web", cls, e["path"],
                                                                      e["web_style"], project_classes, log)
        elif layer == "service":
            text = annotate_class(text, "@Service", "import org.springframework.stereotype.Service;\n")
            log.append(f"{cls}: T9 @Service")
        elif layer == "dao":
            text = to_repository(text, cls, log)
        new_rel = rel.rsplit("/", 1)[0] + f"/{new_name}.java"
        p = out_dir / new_rel
        p.parent.mkdir(parents=True, exist_ok=True)
        text = _clean(text)
        p.write_text(text)
        file_map[rel] = new_rel
        if text != src:
            diffs.append({"legacy": rel, "modern": new_rel, "diff": "".join(difflib.unified_diff(
                src.splitlines(True), text.splitlines(True), fromfile=f"legacy/{rel}", tofile=f"modern/{new_rel}"))})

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
    return {"log": log, "diffs": diffs, "file_map": file_map, "model": model_stats}
