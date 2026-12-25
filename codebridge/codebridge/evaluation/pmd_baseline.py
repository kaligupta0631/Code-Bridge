"""PMD and CPD as the smell baseline (SRS FR-E2).

PMD runs the stock rules closest to each CodeBridge smell type (pmd_ruleset.xml) with PMD's own
default thresholds; CPD looks for copy-paste. Nothing is tuned to the generator, so the scores show
how far an off-the-shelf tool gets on the same ground truth.

  PMD rule                                   CodeBridge smell
  GodClass                                   god_class
  NcssCount (method level)                   long_method
  MutableStaticState                         static_mutable
  EmptyCatchBlock, AvoidPrintStackTrace      swallowed_exception
  AvoidLiteralsInIfCondition                 magic_number
  CPD duplication (each occurrence)          copy_paste
  (no stock rule)                            sql_concat
"""
from __future__ import annotations

import json
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

from ..tools import find_tool
from .score import match_spans, prf

RULESET = Path(__file__).with_name("pmd_ruleset.xml")
RULE_TO_SMELL = {"GodClass": "god_class", "NcssCount": "long_method", "MutableStaticState": "static_mutable",
                 "EmptyCatchBlock": "swallowed_exception", "AvoidPrintStackTrace": "swallowed_exception",
                 "AvoidLiteralsInIfCondition": "magic_number"}
NOT_COVERED = ("sql_concat",)
CPD_MIN_TOKENS = 100   # the maven-pmd-plugin default


def available() -> bool:
    return find_tool("pmd") is not None


def _rel(project: Path, filename: str) -> str:
    p = Path(filename)
    if not p.is_absolute():
        p = project / p
    return p.resolve().relative_to(project.resolve()).as_posix()


def _pmd(args: list, cwd: Path, timeout: int) -> subprocess.CompletedProcess:
    exe = find_tool("pmd")
    if exe is None:
        raise RuntimeError("PMD not found (set PMD_HOME or put pmd on PATH)")
    return subprocess.run([exe] + args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def run(project_dir, timeout: int = 300) -> dict:
    """Run PMD and CPD on src/main/java. Returns smells in the analyzer's format."""
    project = Path(project_dir)
    with tempfile.TemporaryDirectory() as tmp:  # leave the project folder untouched
        report = Path(tmp) / "pmd.json"
        _pmd(["check", "-d", "src/main/java", "-R", str(RULESET), "-f", "json", "--no-cache", "--no-progress",
              "--no-fail-on-violation", "-r", str(report)], project, timeout)
        data = json.loads(report.read_text())
    smells = []
    for f in data.get("files", []):
        rel = _rel(project, f["filename"])
        for v in f["violations"]:
            t = RULE_TO_SMELL.get(v["rule"])
            if t == "long_method" and "class" in v["description"].split("'")[0].lower():
                continue  # NcssCount also reports whole classes
            if t:
                smells.append({"type": t, "file": rel, "start_line": v["beginline"], "end_line": v["endline"],
                               "rule": v["rule"], "detail": v["description"]})
    cpd = _pmd(["cpd", "-d", "src/main/java", "--minimum-tokens", str(CPD_MIN_TOKENS), "--language", "java",
                "-f", "xml", "--no-fail-on-violation"], project, timeout)
    clones = parse_cpd(cpd.stdout, project)
    return {"smells": smells, "cpd": clones,
            "errors": data.get("processingErrors", []) + data.get("configurationErrors", [])}


def parse_cpd(xml_text: str, project: Path) -> list:
    """One entry per duplication: its occurrences as (file, start, end) spans."""
    if not xml_text.strip():
        return []
    root = ET.fromstring(xml_text)
    ns = root.tag.split("}")[0] + "}" if root.tag.startswith("{") else ""
    out = []
    for d in root.findall(f"{ns}duplication"):
        occ = [{"file": _rel(project, f.get("path")), "start_line": int(f.get("line")),
                "end_line": int(f.get("endline") or f.get("line"))} for f in d.findall(f"{ns}file")]
        out.append({"tokens": int(d.get("tokens")), "lines": int(d.get("lines")), "occurrences": occ})
    return out


def cpd_spans(clones: list, same_file_only: bool) -> list:
    """Copy-paste smells from CPD. same_file_only keeps duplicates whose copies share a file, which
    is the analyzer's definition (clones inside one class); CPD itself reports across files."""
    spans = []
    for d in clones:
        occ = d["occurrences"]
        if same_file_only:
            by_file = defaultdict(list)
            for o in occ:
                by_file[o["file"]].append(o)
            occ = [o for os_ in by_file.values() if len(os_) > 1 for o in os_]
        spans += [{"type": "copy_paste", **o} for o in occ]
    # CPD can report overlapping duplications; keep one span per location
    seen, out = set(), []
    for s in sorted(spans, key=lambda s: (s["file"], s["start_line"], -s["end_line"])):
        if not any(f == s["file"] and a <= s["start_line"] and s["end_line"] <= b for f, a, b in seen):
            seen.add((s["file"], s["start_line"], s["end_line"]))
            out.append(s)
    return out


def score_baseline(res: dict, gt: dict, same_file_cpd: bool = True) -> dict:
    """Per-type P/R/F1 of the PMD/CPD baseline against the ground-truth smells."""
    pred = res["smells"] + cpd_spans(res["cpd"], same_file_cpd)
    by_type = defaultdict(lambda: ([], []))
    for s in pred:
        by_type[s["type"]][0].append(s)
    for s in gt["smells"]:
        by_type[s["type"]][1].append(s)
    per = {t: match_spans(p, g)[0] for t, (p, g) in sorted(by_type.items())}
    tot = [sum(v[k] for v in per.values()) for k in ("tp", "fp", "fn")]
    covered = [v for t, v in per.items() if t not in NOT_COVERED]
    tot_cov = [sum(v[k] for v in covered) for k in ("tp", "fp", "fn")]
    raw_cpd = match_spans(cpd_spans(res["cpd"], False), [s for s in gt["smells"] if s["type"] == "copy_paste"])[0]
    return {"by_type": per, "overall": prf(*tot), "overall_covered_types": prf(*tot_cov),
            "copy_paste_cpd_all_files": raw_cpd, "not_covered": list(NOT_COVERED)}
