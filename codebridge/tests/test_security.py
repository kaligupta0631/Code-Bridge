"""Scanner adapters (OSV-Scanner, Semgrep), the PMD/CPD baseline and the transformer's T13, using
recorded tool output: the suite never runs Java, PMD or the scanners themselves."""
from pathlib import Path

from codebridge.analysis.javaparse import ingest
from codebridge.evaluation import pmd_baseline as pb
from codebridge.generator.generate import generate
from codebridge.security import scanners
from codebridge.tools import WINDOWS, find_tool
from codebridge.transform.rule_based import to_controller_from_servlet_or_action

OSV_JSON = {"results": [{"source": {"path": "pom.xml", "type": "lockfile"}, "packages": [{
    "package": {"name": "commons-collections:commons-collections", "version": "3.2.1", "ecosystem": "Maven"},
    "vulnerabilities": [{"id": "GHSA-fjq5-5j5f-mvxh", "aliases": ["CVE-2015-7501"]},
                        {"id": "GHSA-6hgm-866r-3cjv", "aliases": ["CVE-2015-6420"]},
                        {"id": "GHSA-0000-no-cve", "aliases": []}],
    "groups": [{"ids": ["GHSA-fjq5-5j5f-mvxh"], "aliases": ["CVE-2015-7501"], "max_severity": "9.8"},
               {"ids": ["GHSA-6hgm-866r-3cjv"], "aliases": ["CVE-2015-6420"], "max_severity": ""},
               {"ids": ["GHSA-0000-no-cve"], "max_severity": "5.3"}]}]}]}


def test_parse_osv_prefers_cve_aliases_and_maps_severity():
    v = scanners.parse_osv(OSV_JSON)[("commons-collections:commons-collections", "3.2.1")]
    assert [x["id"] for x in v] == ["CVE-2015-7501", "CVE-2015-6420", "GHSA-0000-no-cve"]
    assert [x["severity"] for x in v] == ["CRITICAL", "UNKNOWN", "MEDIUM"]
    assert v[0]["advisory"] == "GHSA-fjq5-5j5f-mvxh"


def test_dependency_scan_marks_parent_managed_versions_unchecked(tmp_path, monkeypatch):
    (tmp_path / "pom.xml").write_text("""<project><dependencies>
      <dependency><groupId>commons-collections</groupId><artifactId>commons-collections</artifactId>
        <version>3.2.1</version></dependency>
      <dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-web</artifactId>
      </dependency></dependencies></project>""")
    monkeypatch.setattr(scanners, "osv_scan", lambda d: scanners.parse_osv(OSV_JSON))
    r = scanners.dependency_scan(tmp_path)
    assert r["source"] == "OSV-Scanner"
    assert r["unchecked"] == ["org.springframework.boot:spring-boot-starter-web"]
    assert len(r["dependencies"][0]["cves"]) == 3 and r["dependencies"][1]["cves"] == []


def test_scans_fall_back_offline_when_tools_are_off(tmp_path):
    p, gt = generate(2, tmp_path, size="small")
    pm = ingest(p)
    dep, code = scanners.dependency_scan(p, pm), scanners.code_scan(p, pm)   # conftest: scanners off
    assert dep["source"] == "offline CVE table" and code["source"].startswith("built-in")
    assert {c["id"] for d in dep["dependencies"] for c in d["cves"]} == \
           {c["id"] for d in gt["dependencies"] for c in d["cves"]}
    assert any(f["rule"].startswith("CWE-89") for f in code["findings"])


def test_parse_semgrep_relative_paths_and_cwe(tmp_path):
    data = {"results": [{"check_id": "codebridge.security.cwe-89-sql-built-by-concatenation",
                         "path": "src/main/java/com/acme/dao/ItemDao.java",
                         "start": {"line": 20}, "end": {"line": 21},
                         "extra": {"message": "SQL text built\n by concatenation", "severity": "ERROR",
                                   "metadata": {"cwe": ["CWE-89: Improper Neutralization"]}}}]}
    [f] = scanners.parse_semgrep(data, tmp_path)
    assert f["file"] == "src/main/java/com/acme/dao/ItemDao.java" and f["class"] == "ItemDao"
    assert f["rule"] == "CWE-89 SQL text built by concatenation" and f["severity"] == "HIGH"
    assert f["check_id"] == "cwe-89-sql-built-by-concatenation"


def test_semgrep_scans_git_ignored_projects(tmp_path, monkeypatch):
    """Projects live under the git-ignored workspace/; Semgrep skips ignored files unless told not to."""
    (tmp_path / "src/main/java").mkdir(parents=True)
    seen = {}

    class Done:
        returncode, stdout = 0, '{"results": []}'

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return Done()

    monkeypatch.setenv("CODEBRIDGE_SCANNERS", "on")
    monkeypatch.setattr(scanners, "find_tool", lambda tool: "semgrep")
    monkeypatch.setattr(scanners.subprocess, "run", fake_run)
    assert scanners.semgrep_scan(tmp_path) == []
    assert "--no-git-ignore" in seen["cmd"]


def test_semgrep_rules_cover_the_required_cwes():
    import yaml
    rules = yaml.safe_load(scanners.SEMGREP_RULES.read_text())["rules"]
    assert {r["metadata"]["cwe"] for r in rules} >= {"CWE-89", "CWE-209", "CWE-470"}


def test_find_tool_honours_the_environment(tmp_path, monkeypatch):
    exe = tmp_path / "bin" / ("pmd.bat" if WINDOWS else "pmd")
    exe.parent.mkdir()
    exe.write_text("")
    monkeypatch.setenv("PMD_HOME", str(tmp_path))
    assert Path(find_tool("pmd")) == exe


CPD_XML = """<?xml version="1.0" encoding="UTF-8"?>
<pmd-cpd xmlns="https://pmd-code.org/schema/cpd-report">
  <duplication lines="15" tokens="158">
    <file line="91" endline="105" path="{p}/src/main/java/a/web/ItemAction.java"/>
    <file line="123" endline="137" path="{p}/src/main/java/a/web/ItemAction.java"/>
  </duplication>
  <duplication lines="30" tokens="145">
    <file line="39" endline="68" path="{p}/src/main/java/a/dao/ADao.java"/>
    <file line="38" endline="67" path="{p}/src/main/java/a/dao/BDao.java"/>
  </duplication>
</pmd-cpd>"""


def test_cpd_parsing_and_same_file_filter(tmp_path):
    clones = pb.parse_cpd(CPD_XML.format(p=tmp_path.as_posix()), tmp_path)
    assert [len(c["occurrences"]) for c in clones] == [2, 2]
    assert clones[0]["occurrences"][0] == {"file": "src/main/java/a/web/ItemAction.java", "start_line": 91,
                                           "end_line": 105}
    assert len(pb.cpd_spans(clones, same_file_only=False)) == 4
    assert {s["file"] for s in pb.cpd_spans(clones, same_file_only=True)} == {"src/main/java/a/web/ItemAction.java"}


def test_pmd_baseline_scoring_counts_uncovered_types_as_missed():
    gt = {"smells": [{"type": "sql_concat", "file": "A.java", "start_line": 5, "end_line": 6},
                     {"type": "static_mutable", "file": "A.java", "start_line": 2, "end_line": 2}]}
    res = {"smells": [{"type": "static_mutable", "file": "A.java", "start_line": 2, "end_line": 2}], "cpd": []}
    s = pb.score_baseline(res, gt)
    assert s["by_type"]["static_mutable"]["f1"] == 1.0 and s["by_type"]["sql_concat"]["recall"] == 0.0
    assert s["overall"]["recall"] == 0.5 and s["overall_covered_types"]["f1"] == 1.0


SERVLET_WITH_SINK = """package com.acme.web;

import com.acme.dao.ItemDao;
import com.acme.util.AuditSink;
import com.acme.util.ConsoleAuditSink;
import javax.servlet.http.HttpServlet;
import javax.servlet.http.HttpServletRequest;
import javax.servlet.http.HttpServletResponse;

public class ItemServlet extends HttpServlet {

    private ItemDao dao = new ItemDao();
    private AuditSink audit = new ConsoleAuditSink();

    protected void doPost(HttpServletRequest request, HttpServletResponse response) {
        audit.record("1", dao.toString());
    }
}
"""


def test_t13_keeps_interface_typed_fields_out_of_injection():
    log = []
    _, text = to_controller_from_servlet_or_action(
        SERVLET_WITH_SINK, "com.acme.web", "ItemServlet", "item", "servlet",
        {"ItemServlet", "ItemDao", "AuditSink", "ConsoleAuditSink"}, log)
    assert "    private AuditSink audit = new ConsoleAuditSink();" in text
    assert "public ItemController(ItemDao dao) {" in text and "AuditSink audit)" not in text
    assert any("T13" in line for line in log)
