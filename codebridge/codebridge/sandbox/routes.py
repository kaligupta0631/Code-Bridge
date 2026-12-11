"""Map legacy URLs to the migrated app's URLs, so golden-master requests can be replayed on it.

Legacy routes come from web.xml (servlets), struts-config.xml (`/x.do`) and JAX-RS `@Path` under the
Jersey servlet's mapping. Migrated routes come from each controller's class-level `@RequestMapping`.
A legacy web class `XServlet`, `XAction` or `XResource` is matched with `XController`.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

WEB_SUFFIX = re.compile(r"(Servlet|Action|Resource)$")
CLASS_PATH = re.compile(r'@(Path|RequestMapping)\(\s*(?:value\s*=\s*)?"([^"]*)"\s*\)\s*(?:@\w+(?:\([^)]*\))?\s*)*'
                        r"public\s+class\s+(\w+)")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _xml(path: Path):
    try:
        return ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return None


def _children(node, name):
    return [c for c in node if _local(c.tag) == name]


def _text(node, name) -> str:
    for c in node:
        if _local(c.tag) == name:
            return (c.text or "").strip()
    return ""


def legacy_routes(project: str | Path) -> dict[str, tuple[str, bool]]:
    """class stem -> (legacy URL prefix, is_prefix). Servlet and Struts routes match exactly."""
    project = Path(project)
    routes, jaxrs_base, struts_suffix = {}, None, ".do"
    web = _xml(project / "src/main/webapp/WEB-INF/web.xml")
    if web is not None:
        classes = {_text(s, "servlet-name"): _text(s, "servlet-class") for s in _children(web, "servlet")}
        for mp in _children(web, "servlet-mapping"):
            cls, pattern = classes.get(_text(mp, "servlet-name"), ""), _text(mp, "url-pattern")
            if "jersey" in cls.lower() or "ws.rs" in cls.lower():
                jaxrs_base = pattern.rstrip("*").rstrip("/")
            elif "struts" in cls.lower() and pattern.startswith("*."):
                struts_suffix = pattern[1:]
            elif cls and not pattern.startswith("*"):
                routes[WEB_SUFFIX.sub("", cls.rsplit(".", 1)[-1])] = (pattern, False)
    struts = _xml(project / "src/main/webapp/WEB-INF/struts-config.xml")
    if struts is not None:
        for act in struts.iter():
            if _local(act.tag) == "action" and act.get("path") and act.get("type"):
                routes[WEB_SUFFIX.sub("", act.get("type").rsplit(".", 1)[-1])] = (act.get("path") + struts_suffix, False)
    if jaxrs_base is not None:
        for f in project.glob("src/main/java/**/*.java"):
            for kind, path, cls in CLASS_PATH.findall(f.read_text(errors="replace")):
                if kind == "Path":
                    routes[WEB_SUFFIX.sub("", cls)] = (jaxrs_base + "/" + path.strip("/"), True)
    return routes


def modern_routes(project: str | Path) -> dict[str, str]:
    """class stem -> controller base path."""
    out = {}
    for f in Path(project).glob("src/main/java/**/*.java"):
        for kind, path, cls in CLASS_PATH.findall(f.read_text(errors="replace")):
            if kind == "RequestMapping" and cls.endswith("Controller"):
                out[cls[: -len("Controller")]] = "/" + path.strip("/")
    return out


def route_map(legacy: str | Path, modern: str | Path) -> list[dict]:
    """[{entity, legacy, modern, prefix}] for every web class found on both sides."""
    old, new = legacy_routes(legacy), modern_routes(modern)
    return [{"entity": k, "legacy": old[k][0], "modern": new[k], "prefix": old[k][1]}
            for k in sorted(old) if k in new]


def translator(routes: list[dict]):
    """Function mapping a legacy request path to the migrated app's path (unknown paths unchanged)."""
    exact = {r["legacy"]: r["modern"] for r in routes if not r["prefix"]}
    prefixes = sorted(((r["legacy"], r["modern"]) for r in routes if r["prefix"]), key=lambda x: -len(x[0]))

    def translate(path: str) -> str:
        if path in exact:
            return exact[path]
        for old, new in prefixes:
            if path == old or path.startswith(old + "/"):
                return new + path[len(old):]
        return path
    return translate
