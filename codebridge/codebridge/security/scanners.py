"""Security Scan agent tools (SRS FR-S1, FR-S2, FR-S4).

dependency_scan()  OSV-Scanner on pom.xml (`osv-scanner scan source -L pom.xml --no-resolve`). It sends
                   the dependency coordinates (group, artifact, version) to api.osv.dev. Dependencies
                   without an explicit version (managed by a parent such as spring-boot-starter-parent)
                   cannot be checked this way and are listed as `unchecked`.
code_scan()        Semgrep OSS with the local rules in semgrep_rules.yml, offline and with metrics off.
                   CODEBRIDGE_SEMGREP_CONFIG=p/java switches to the registry pack (downloads rules).

Either one falls back to the built-in analysis (offline CVE table, Semgrep-style checks) when the
tool is not installed, fails or times out (FR-S4), and the result says which source was used.
CODEBRIDGE_SCANNERS=off forces the fallback (the test suite sets it).
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from ..analysis.analyzers import code_security, dependency_cves
from ..analysis.javaparse import ProjectModel, parse_pom
from ..tools import find_tool

SEMGREP_RULES = Path(__file__).with_name("semgrep_rules.yml")
OSV_TIMEOUT = 180
SEMGREP_TIMEOUT = 300
SEMGREP_SEVERITY = {"ERROR": "HIGH", "WARNING": "MEDIUM", "INFO": "LOW"}


def scanners_enabled() -> bool:
    return os.environ.get("CODEBRIDGE_SCANNERS", "on").lower() not in ("off", "0", "false", "no")


def _cvss_level(score: str | None) -> str:
    try:
        s = float(score)
    except (TypeError, ValueError):
        return "UNKNOWN"
    return "CRITICAL" if s >= 9 else "HIGH" if s >= 7 else "MEDIUM" if s >= 4 else "LOW"


# ----------------------------------------------------------------------------
# OSV-Scanner
# ----------------------------------------------------------------------------
def parse_osv(data: dict) -> dict:
    """OSV-Scanner JSON -> {(group:artifact, version): [{id, severity, advisory, aliases}]}.
    The id is the CVE alias when the advisory has one, so it lines up with the CVE table."""
    out = {}
    for r in data.get("results", []):
        for pk in r.get("packages", []):
            p = pk["package"]
            sev = {}
            for g in pk.get("groups", []):
                for i in g.get("ids", []) + g.get("aliases", []):
                    sev[i] = g.get("max_severity")
            vulns = []
            for v in pk.get("vulnerabilities", []):
                cves = sorted(a for a in v.get("aliases", []) if a.startswith("CVE-"))
                vulns.append({"id": cves[0] if cves else v["id"], "advisory": v["id"], "aliases": cves,
                              "severity": _cvss_level(sev.get(v["id"]))})
            out[(p["name"], p.get("version", ""))] = vulns
    return out


def osv_scan(project_dir, modules=("",)) -> dict | None:
    """Run OSV-Scanner on the project's POM (and each module's); None if it is unavailable or failed."""
    exe = find_tool("osv-scanner") if scanners_enabled() else None
    poms = [p for p in dict.fromkeys(Path(project_dir) / m / "pom.xml" for m in ("", *modules)) if p.exists()]
    if exe is None or not poms:
        return None
    try:
        r = subprocess.run([exe, "scan", "source", *[a for p in poms for a in ("-L", str(p))], "--no-resolve",
                            "--format", "json"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=OSV_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode not in (0, 1):  # 1 = vulnerabilities found
        return None
    try:
        return parse_osv(json.loads(r.stdout or "{}"))
    except json.JSONDecodeError:
        return None


def dependency_scan(project_dir, pm: ProjectModel | None = None) -> dict:
    """Dependencies with their known vulnerabilities, from OSV-Scanner or the offline table."""
    pom = pm.pom if pm is not None else parse_pom(Path(project_dir) / "pom.xml")
    deps = pom.get("dependencies", [])
    mods = tuple(m for m in pm.modules if m) if pm is not None else ()
    found = osv_scan(project_dir, mods) if mods else osv_scan(project_dir)
    if found is None:
        table = dependency_cves(pm) if pm is not None else dependency_cves(_PomOnly(pom))
        return {"source": "offline CVE table", "dependencies": table, "unchecked": []}
    rows, unchecked = [], []
    for d in deps:
        if not d["version"]:
            unchecked.append(f"{d['groupId']}:{d['artifactId']}")
        rows.append({**d, "cves": found.get((f"{d['groupId']}:{d['artifactId']}", d["version"]), [])})
    return {"source": "OSV-Scanner", "dependencies": rows, "unchecked": unchecked}


class _PomOnly:
    """Just enough of a ProjectModel for dependency_cves()."""

    def __init__(self, pom: dict):
        self.pom = pom


# ----------------------------------------------------------------------------
# Semgrep
# ----------------------------------------------------------------------------
def parse_semgrep(data: dict, project_dir) -> list:
    root = Path(project_dir).resolve()
    out = []
    for r in data.get("results", []):
        p = Path(r["path"])
        p = (p if p.is_absolute() else root / p).resolve()
        rel = p.relative_to(root).as_posix() if p.is_relative_to(root) else p.as_posix()
        extra = r.get("extra", {})
        cwe = extra.get("metadata", {}).get("cwe", "")
        cwe = (cwe[0] if isinstance(cwe, list) and cwe else cwe or "").split(":")[0]
        msg = " ".join(extra.get("message", "").split())
        out.append({"rule": f"{cwe} {msg}".strip() if cwe else msg, "check_id": r["check_id"].split(".")[-1],
                    "severity": SEMGREP_SEVERITY.get(extra.get("severity", ""), "LOW"), "class": p.stem,
                    "file": rel, "start_line": r["start"]["line"], "end_line": r["end"]["line"]})
    return out


def semgrep_scan(project_dir) -> list | None:
    """Run Semgrep on src/main/java; None if it is unavailable or failed."""
    exe = find_tool("semgrep") if scanners_enabled() else None
    src = Path(project_dir) / "src/main/java"
    if exe is None or not src.exists():
        return None
    config = os.environ.get("CODEBRIDGE_SEMGREP_CONFIG", str(SEMGREP_RULES))
    env = {**os.environ, "PYTHONUTF8": "1", "SEMGREP_SEND_METRICS": "off"}
    try:
        # --no-git-ignore: projects live under workspace/, which git ignores, and Semgrep skips
        # git-ignored files by default (it then scanned nothing and reported no findings).
        r = subprocess.run([exe, "--config", config, "--metrics=off", "--json", "--quiet", "--no-git-ignore",
                            "src/main/java"],
                           cwd=project_dir, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=SEMGREP_TIMEOUT, env=env)
        data = json.loads(r.stdout or "{}")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    if r.returncode not in (0, 1) or "results" not in data:
        return None
    return parse_semgrep(data, project_dir)


def code_scan(project_dir, pm: ProjectModel) -> dict:
    found = semgrep_scan(project_dir)
    if found is None:
        return {"source": "built-in Semgrep-style checks", "findings": code_security(pm)}
    return {"source": "Semgrep (" + ("local rules" if "CODEBRIDGE_SEMGREP_CONFIG" not in os.environ
                                     else os.environ["CODEBRIDGE_SEMGREP_CONFIG"]) + ")", "findings": found}
