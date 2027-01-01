"""Golden master (FR-G11) and sandbox record/replay (FR-V4, FR-V5) without Java or Docker:
apps are stood in for by a small HTTP server that answers from a table."""
import json
import os
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

import pytest

from codebridge.analysis.run import analyze
from codebridge.generator import golden
from codebridge.generator.generate import generate
from codebridge.sandbox import check, replay as rp, runner
from codebridge.sandbox.routes import legacy_routes, route_map, translator
from codebridge.transform.rule_based import transform_project


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    p, gt = generate(7, tmp_path_factory.mktemp("gen"), size="small", difficulty="hard")
    return p, gt


@pytest.fixture(scope="module")
def migrated(project, tmp_path_factory):
    p, gt = project
    out = tmp_path_factory.mktemp("stage") / "modern"
    transform_project(p, out, analyze(p), gt["meta"])
    return out


# ---------------------------------------------------------------------------- generator side
def test_golden_master_covers_every_endpoint(project):
    p, gt = project
    s = gt["golden_master"]
    doc = json.loads((p / golden.CASES_FILE).read_text())
    assert s["endpoints_covered"] == s["endpoints"] > 0
    assert s["cases"] == len(doc["cases"]) and len({c["id"] for c in doc["cases"]}) == len(doc["cases"])
    assert s["seed_rows"] == (p / golden.SEED_FILE).read_text().count("INSERT INTO")
    assert {c["kind"] for c in doc["cases"]} == {"read", "operation", "write"}
    assert all(c["expected"]["status"] == 200 for c in doc["cases"])
    # every rule outcome of every entity shows up in some HTTP response
    bodies = {c["expected"]["body"] for c in doc["cases"]}
    for r in gt["business_rules"]:
        if r["shape"] != "tier":
            assert r["outcome"] in bodies


def test_golden_master_is_deterministic(project, tmp_path):
    p, _ = project
    q, _ = generate(7, tmp_path, size="small", difficulty="hard")
    for f in (golden.CASES_FILE, golden.SEED_FILE):
        assert (p / f).read_text() == (q / f).read_text()


def test_golden_master_models_the_writes(project):
    p, gt = project
    doc = json.loads((p / golden.CASES_FILE).read_text())
    for ent in gt["meta"]["entities"]:
        cases = [c for c in doc["cases"] if c["entity"] == ent["name"]]
        lists = [c["expected"]["body"] for c in cases if c["endpoint"].endswith(("op=list", "GET /"))]
        before, after = lists[0], lists[-1]
        if "insert" in ent["crud"]:
            assert "-NEW1," in after and "-NEW1," not in before
        if "deleteById" in ent["crud"]:
            assert before.count("\n") - after.count("\n") == 1 - 2 * ("insert" in ent["crud"])


def test_java_semantics_helpers():
    assert golden.java_double(1_000_000.0) == "1000000.0" and golden.java_double(12.25) == "12.25"
    assert golden.java_double(-1) == "-1.0" and golden.java_double(0) == "0.0"
    with pytest.raises(ValueError):
        golden.java_double(1e7)          # Java prints 1.0E7: outside the range the cases use
    assert golden.parse_amount(None) == golden.parse_amount("abc") == -1.0 and golden.parse_amount("2.5") == 2.5
    assert golden.parse_level(None) == golden.parse_level("x") == 0 and golden.parse_level(" 7 ") == 7


# ---------------------------------------------------------------------------- routes
def test_route_map_follows_the_migration(project, migrated):
    p, gt = project
    routes = {r["entity"]: r for r in route_map(p, migrated)}
    assert set(routes) == {e["name"] for e in gt["meta"]["entities"]}
    t = translator(list(routes.values()))
    for e in gt["meta"]["entities"]:
        old = {"servlet": f"/{e['path']}", "struts": f"/{e['path']}.do", "jaxrs": f"/api/{e['path']}"}[e["web_style"]]
        assert legacy_routes(p)[e["name"]][0] == old
        assert t(old) == f"/{e['path']}"
        if e["web_style"] == "jaxrs":
            assert t(f"{old}/X-1/{e['operation']}") == f"/{e['path']}/X-1/{e['operation']}"
    assert t("/somewhere/else") == "/somewhere/else"


# ---------------------------------------------------------------------------- replay against a fake app
class _Table(BaseHTTPRequestHandler):
    answers: dict = {}   # request -> responses in replay order (the same request recurs after writes)

    def _answer(self):
        u = urlsplit(self.path)
        key = (self.command, u.path, tuple(sorted(parse_qsl(u.query, keep_blank_values=True))))
        queue = self.answers.get(key)
        status, body = queue.pop(0) if queue else (404, "no such case")
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = _answer

    def log_message(self, *a):
        pass


@contextmanager
def fake_app(cases, translate=lambda x: x, override=None):
    answers = {}
    for i, c in enumerate(cases):
        r = c["request"]
        key = (r["method"], translate(r["path"]), tuple(sorted(r["query"].items())))
        answer = (200, override[i]) if i in (override or {}) else (c["expected"]["status"], c["expected"]["body"])
        answers.setdefault(key, []).append(answer)
    handler = type("H", (_Table,), {"answers": answers})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield runner.App("fake", "test", f"http://127.0.0.1:{srv.server_address[1]}", lambda: "")
    finally:
        srv.shutdown()
        srv.server_close()


def test_replay_and_compare(project):
    p, _ = project
    cases = rp.load_cases(p)["cases"][:30]
    with fake_app(cases) as app:
        got = rp.replay(app.base_url, cases)
    res = rp.compare(cases, got, [c["expected"] for c in cases])
    assert res["rate"] == 1.0 and res["mismatches"] == []
    with fake_app(cases, override={3: "something else"}) as app:
        got = rp.replay(app.base_url, cases)
    res = rp.compare(cases, got, [c["expected"] for c in cases])
    assert res["matched"] == len(cases) - 1 and res["mismatches"][0]["id"] == cases[3]["id"]
    assert rp.same({"status": 500, "body": "<html>a"}, {"status": 500, "body": "{json}"})   # error pages differ


def test_a_network_proxy_is_not_used_for_the_local_apps(project, monkeypatch):
    """Behind a proxy (a college network) the requests to 127.0.0.1 went to it and the run hung for minutes."""
    for k in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(k, "http://127.0.0.1:9")
    for k in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(k, raising=False)
    cases = rp.load_cases(project[0])["cases"][:3]
    with fake_app(cases) as app:
        runner.wait_http(app.base_url, 3)
        assert rp.replay(app.base_url, cases) == [c["expected"] for c in cases]


def test_golden_check_records_replays_and_caches(project, migrated, monkeypatch, tmp_path):
    p, _ = project
    cases = rp.load_cases(p)["cases"]
    t = translator(route_map(p, migrated))
    started = []

    @contextmanager
    def fake_running_app(kind, proj, gm_dir, mode, log=print):
        started.append(kind)
        override = {5: "CHANGED"} if kind == "modern" else None
        with fake_app(cases, t if kind == "modern" else (lambda x: x), override) as app:
            yield app

    monkeypatch.setattr(check, "pick_mode", lambda mode: "docker")
    monkeypatch.setattr(check, "running_app", fake_running_app)
    res = check.golden_check(p, migrated, "docker", log=lambda m: None, cache_dir=tmp_path)
    assert res["status"] == "ran" and res["reference"] == "legacy recording"
    assert res["legacy_vs_expected"]["rate"] == 1.0
    assert res["preservation"]["matched"] == len(cases) - 1
    assert res["preservation"]["mismatches"][0]["id"] == cases[5]["id"]
    assert "preserved" in check.summary(res)
    res2 = check.golden_check(p, migrated, "docker", log=lambda m: None, cache_dir=tmp_path)
    assert res2["legacy_cached"] and started == ["legacy", "modern", "modern"]


def test_a_timeout_is_not_recorded_as_the_old_behaviour(project, migrated, monkeypatch, tmp_path):
    """study-10: two requests timed out on a busy laptop, and the stored recording then failed a correct migration."""
    p, _ = project
    cases = rp.load_cases(p)["cases"]
    t, started, busy = translator(route_map(p, migrated)), [], [True]

    @contextmanager
    def fake_running_app(kind, proj, gm_dir, mode, log=print):
        started.append(kind)
        with fake_app(cases, t if kind == "modern" else (lambda x: x)) as app:
            yield app

    def replay(url, cs, translate=lambda x: x):
        got = [c["expected"] for c in cs]
        return [{"status": 0, "body": "<no response: timed out>"}, *got[1:]] if busy[0] and started[-1] == "legacy" else got

    monkeypatch.setattr(check, "pick_mode", lambda mode: "local")
    monkeypatch.setattr(check, "running_app", fake_running_app)
    monkeypatch.setattr(check.rp, "replay", replay)
    res = check.golden_check(p, migrated, "local", log=lambda m: None, cache_dir=tmp_path)
    assert res["rate"] == 1.0 and res["reference"].startswith("generator prediction") and "1 of" in res["legacy_error"]
    assert not list(tmp_path.rglob("*.json"))                                        # recorded again next time
    busy[0] = False
    assert check.golden_check(p, migrated, "local", log=lambda m: None, cache_dir=tmp_path)["reference"] == "legacy recording"
    stored = next(tmp_path.rglob("*.json"))
    old = json.loads(stored.read_text())
    old["responses"][0] = {"status": 0, "body": "<no response: timed out>"}          # stored before this was fixed
    stored.write_text(json.dumps(old))
    res = check.golden_check(p, migrated, "local", log=lambda m: None, cache_dir=tmp_path)
    assert not res["legacy_cached"] and res["rate"] == 1.0


def test_golden_check_skips_cleanly(project, migrated, monkeypatch, tmp_path):
    assert check.golden_check(migrated, migrated, "auto")["status"].startswith("skipped: no golden-master")
    monkeypatch.setattr(check, "pick_mode", lambda mode: None)
    assert check.golden_check(project[0], migrated, "auto")["status"].startswith("skipped: neither")


def test_project_hash_ignores_build_output(project, tmp_path):
    p, _ = project
    h = check.project_hash(p)
    (p / "target").mkdir(exist_ok=True)
    (p / "target" / "x.class").write_bytes(b"\xca\xfe")
    assert check.project_hash(p) == h


# ---------------------------------------------------------------------------- runner
def test_docker_command_is_capped_and_local_only(tmp_path):
    cmd = runner.docker_run_command("legacy", "cb-x", tmp_path, tmp_path, tmp_path)
    s = " ".join(cmd)
    assert "--memory 2g" in s and "--memory-swap 2g" in s and "--cpus 2" in s
    assert "127.0.0.1::8080" in s
    assert s.count("readonly") == 2                      # project and seed are read-only
    assert cmd[-1] == runner.IMAGES["legacy"]


def test_pick_mode(monkeypatch):
    monkeypatch.setattr(runner, "docker_available", lambda: False)
    monkeypatch.setattr(runner, "local_available", lambda: True)
    assert runner.pick_mode("auto") == "local" and runner.pick_mode("docker") is None
    with pytest.raises(ValueError):
        runner.pick_mode("cloud")


def test_stop_ends_the_whole_process_tree(tmp_path):
    """Local mode starts `java`, which on Windows is often a launcher that runs the real JVM as a child."""
    import subprocess
    import sys
    import time
    from codebridge.sandbox.runner import _start, _stop
    pid_file = tmp_path / "child.pid"
    child = "import os, time; open(r'%s', 'w').write(str(os.getpid())); time.sleep(120)" % pid_file
    parent = "import subprocess, sys; subprocess.run([sys.executable, '-c', %r])" % child
    with open(tmp_path / "out.log", "w") as fh:
        proc = _start([sys.executable, "-c", parent], fh, tmp_path)
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text():
            break
        time.sleep(0.1)
    pid = int(pid_file.read_text())
    _stop(proc)
    time.sleep(0.5)
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        assert str(pid) not in out
    else:
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        assert not alive
