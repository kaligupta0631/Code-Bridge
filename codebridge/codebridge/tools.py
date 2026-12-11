"""Find the optional external tools: PMD (smell baseline), OSV-Scanner and Semgrep (security scan).

None of them is needed to run CodeBridge. Each caller falls back to the built-in analysis when its
tool is missing, and says which one it used. Lookup order for each tool:

  1. an environment variable naming the executable or its install folder
     (PMD_HOME, OSV_SCANNER, SEMGREP),
  2. the PATH,
  3. the tools folder: CODEBRIDGE_TOOLS, default ~/tools (layout as in README.md).
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

WINDOWS = sys.platform.startswith("win")
EXTS = (".bat", ".cmd", ".exe", "") if WINDOWS else ("",)

# tool -> (executable name, environment variable, globs under the tools folder)
TOOLS = {
    "pmd": ("pmd", "PMD_HOME", ["pmd/pmd-bin-*/bin/pmd", "pmd-bin-*/bin/pmd"]),
    "osv-scanner": ("osv-scanner", "OSV_SCANNER", ["osv-scanner/osv-scanner", "osv-scanner/osv-scanner_*"]),
    "semgrep": ("semgrep", "SEMGREP", ["semgrep-venv/Scripts/semgrep", "semgrep-venv/bin/semgrep"]),
}


def _executable(p: Path) -> str | None:
    for ext in EXTS:
        c = p.with_name(p.name + ext)
        if c.is_file():
            return str(c)
    return None


def tools_dir() -> Path:
    return Path(os.environ.get("CODEBRIDGE_TOOLS", Path.home() / "tools"))


def find_tool(tool: str) -> str | None:
    exe, env, globs = TOOLS[tool]
    v = os.environ.get(env)
    if v:
        p = Path(v)
        if p.is_file():
            return str(p)
        for c in (p / "bin" / exe, p / exe):
            hit = _executable(c)
            if hit:
                return hit
    hit = shutil.which(exe)
    if hit:
        return hit
    base = tools_dir()
    for g in globs:
        for c in sorted(base.glob(g + "*"), reverse=True):  # newest version first
            if c.is_file() and (not WINDOWS or c.suffix.lower() in (".bat", ".cmd", ".exe")):
                return str(c)
    return None
