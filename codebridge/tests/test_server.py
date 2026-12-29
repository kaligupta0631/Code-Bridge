"""Server mode (docs/deploy.md): accounts, limits, uploads from strangers, and one user never reaching another."""
import io
import shutil
import subprocess
import tempfile
import threading
import uuid
import zipfile
from pathlib import Path

import pytest

from codebridge.generator.generate import generate
from codebridge.pipeline.graph import build_graph, job_config, job_result, pending_interrupt, sqlite_checkpointer
from codebridge.sandbox import runner
from codebridge.server import store as store_module
from codebridge.server import worker
from codebridge.server.config import Limits
from codebridge.server.space import UserSpace
from codebridge.server.store import DAY, Refused, Store
from codebridge.server.uploads import unpack

ROOT = Path(__file__).resolve().parents[1]
PW = "correct horse battery"


class Clock:
    now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def fast_hashing(monkeypatch):
    monkeypatch.setattr(store_module, "SCRYPT", {"n": 16, "r": 8, "p": 1})
    monkeypatch.setattr(store_module, "_NOBODY", store_module.hash_password("x"))


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def st(tmp_path, clock):
    return Store(tmp_path / "server.sqlite", Limits(), clock)


def job_id():
    return str(uuid.uuid4())


# ---------------------------------------------------------------------------- accounts
def test_sign_up_and_in(st, clock):
    u = st.sign_up("asha", PW)
    token = st.sign_in("ASHA", PW)
    assert st.session_user(token) == u
    raw = st.path.read_bytes() + b"".join(p.read_bytes() for p in st.path.parent.glob("server.sqlite-*"))
    assert PW.encode() not in raw and token.encode() not in raw          # only hashes are stored
    with pytest.raises(Refused, match="Wrong user name or password"):
        st.sign_in("asha", "wrong password")
    with pytest.raises(Refused, match="Wrong user name or password"):    # the same answer for an unknown name
        st.sign_in("nobody", "wrong password")
    st.sign_out(token)
    assert st.session_user(token) is None and st.session_user(None) is None and st.session_user("made-up") is None
    token = st.sign_in("asha", PW)
    clock.now += 8 * DAY
    assert st.session_user(token) is None                                # expired


@pytest.mark.parametrize("name, password", [("ab", PW), ("../etc", PW), ("a b c", PW), ("asha", "short"), ("asha", "asha-asha-asha")])
def test_bad_names_and_passwords(st, name, password):
    with pytest.raises(Refused):
        st.sign_up(name, password)


def test_names_are_unique_and_accounts_limited(tmp_path, clock):
    st = Store(tmp_path / "s.sqlite", Limits(max_users=2), clock)
    st.sign_up("asha", PW, "1")
    with pytest.raises(Refused, match="taken"):
        st.sign_up("Asha", PW, "2")
    st.sign_up("ben", PW, "3")
    with pytest.raises(Refused, match="number of accounts"):
        st.sign_up("chen", PW, "4")


def test_guessing_is_throttled(st, clock):
    st.sign_up("asha", PW)
    for _ in range(8):
        with pytest.raises(Refused, match="Wrong"):
            st.sign_in("asha", "guess", "6.6.6.6")
    with pytest.raises(Refused, match="Too many attempts"):
        st.sign_in("asha", PW, "6.6.6.6")
    assert st.sign_in("asha", PW, "1.1.1.1")                             # the owner, elsewhere, is not locked out
    clock.now += 901
    assert st.sign_in("asha", PW, "6.6.6.6")


def test_disabling_ends_sessions(st):
    u = st.sign_up("asha", PW)
    token = st.sign_in("asha", PW)
    st.set_disabled(u, True)
    assert st.session_user(token) is None
    with pytest.raises(Refused):
        st.sign_in("asha", PW)


# ---------------------------------------------------------------------------- queue and limits
def test_daily_limits_and_one_job_at_a_time(st, clock):
    u, v = st.sign_up("asha", PW), st.sign_up("ben", PW)
    for i in range(st.limits.migrations_per_day):
        j = job_id()
        st.enqueue(u, j, "start", {}, project="p")
        with pytest.raises(Refused, match="already running"):
            st.enqueue(u, j, "decide", {})
        with pytest.raises(Refused, match="Another job of yours"):
            st.enqueue(u, job_id(), "start", {}, project="p")
        st.finish(st.claim()["id"], True)
        st.enqueue(u, j, "decide", {}, migration=True)
        st.finish(st.claim()["id"], True)
    assert st.migrations_left(u) == 0 and st.migrations_left(v) == st.limits.migrations_per_day
    with pytest.raises(Refused, match="Daily limit reached: 5 migrations"):
        st.enqueue(u, j, "decide", {}, migration=True)
    st.enqueue(u, j, "decide", {})                                       # a rejection runs no model: still free
    clock.now += DAY + 1
    assert st.migrations_left(u) == 5


def test_limits_hold_for_all_users_together(tmp_path, clock):
    st = Store(tmp_path / "s.sqlite", Limits(server_migrations_per_day=2, queue_max=3), clock)
    users = [st.sign_up(f"user{i}", PW, str(i)) for i in range(5)]
    for u in users[:2]:
        st.enqueue(u, job_id(), "start", {}, project="p", migration=True)
    with pytest.raises(Refused, match="server has reached its migrations"):
        st.enqueue(users[2], job_id(), "start", {}, project="p", migration=True)
    st.enqueue(users[2], job_id(), "start", {}, project="p")
    with pytest.raises(Refused, match="queue is full"):
        st.enqueue(users[3], job_id(), "start", {}, project="p")
    assert len(st.jobs(users[3])) == 0                                   # a refused request leaves nothing behind


def test_simultaneous_clicks_pass_a_limit_once(tmp_path):
    st = Store(tmp_path / "s.sqlite", Limits(uploads_per_day=3))
    u, ok, no = st.sign_up("asha", PW), [], []

    def click():
        try:
            st.spend(u, "upload")
            ok.append(1)
        except Refused:
            no.append(1)
    ts = [threading.Thread(target=click) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert (len(ok), len(no)) == (3, 9)


def test_a_job_belongs_to_its_user(st):
    u, v = st.sign_up("asha", PW), st.sign_up("ben", PW)
    j = job_id()
    st.enqueue(u, j, "start", {}, project="secret-project")
    st.finish(st.claim()["id"], True)
    for kind in ("start", "decide"):
        with pytest.raises(Refused, match="does not exist"):
            st.enqueue(v, j, kind, {}, project="x")
    assert st.last_task(v, j) is None and st.jobs(v) == [] and st.jobs(u)[0]["project"] == "secret-project"


def test_the_queue_is_fair_and_survives_a_restart(tmp_path, clock):
    st = Store(tmp_path / "s.sqlite", Limits(active_jobs=5), clock)
    u, v = st.sign_up("asha", PW), st.sign_up("ben", PW)
    for _ in range(3):
        st.enqueue(u, job_id(), "start", {}, project="p")
    st.finish(st.claim()["id"], True)
    st.enqueue(v, job_id(), "start", {}, project="p")
    first = st.claim()
    assert first["user_id"] == v.id                                      # ben had no turn yet
    again = Store(tmp_path / "s.sqlite", Limits(), clock)                # the server restarts during ben's task
    assert again.recover() == (1, 0) and again.claim()["id"] == first["id"]
    assert again.recover() == (0, 1) and again.task(first["id"])["status"] == "failed"
    assert again.sign_in("asha", PW) and len(again.jobs(u)) == 3


# ---------------------------------------------------------------------------- folders
def test_a_user_cannot_name_another_folder(tmp_path):
    a, b = (UserSpace(uuid.uuid4().hex, tmp_path).create() for _ in range(2))
    (b.uploads / "p").mkdir()
    assert b.project(b.uploads / "p") == (b.uploads / "p").resolve() and a.projects() == []
    for bad in (b.uploads / "p", a.uploads / ".." / ".." / b.root.name / "uploads" / "p", a.uploads, tmp_path, "/"):
        with pytest.raises(ValueError):
            a.project(bad)
    for bad in ("..", "../x", "A" * 32, ""):
        with pytest.raises(ValueError):
            UserSpace(bad, tmp_path)
    with pytest.raises(ValueError):
        a.job_dirs("../../x", "p")
    assert a.job_dirs(job_id(), "p") != a.job_dirs(job_id(), "p")


# ---------------------------------------------------------------------------- uploads
POM = "<project><modelVersion>4.0.0</modelVersion><groupId>a.b</groupId><artifactId>shop</artifactId></project>"
JAVA = "package a.b;\npublic class Shop {\n    public int total(int x) { if (x > 10) { return x; } return 0; }\n}\n"


def archive(entries: dict, base=True) -> io.BytesIO:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in {**({"pom.xml": POM, "src/main/java/a/b/Shop.java": JAVA} if base else {}), **entries}.items():
            z.writestr(name, data)
    buf.seek(0)
    return buf


def test_upload_keeps_sources_only(tmp_path):
    r = unpack(archive({"lib/evil.jar": b"PK", "run.sh": "rm -rf /", ".mvn/extensions.xml": "<extensions/>",
                        "ground_truth.json": "{}", "golden_master/cases.json": '[{"path": "@evil.example/"}]',
                        "src/main/java/a/b/Old.java": "// caf\xe9\npackage a.b; class Old {}".encode("latin-1")}),
               "../../My Shop!.zip", tmp_path, Limits())
    p = r["project"]
    assert p.parent == tmp_path and p.name.startswith("my-shop-")
    kept = {f.relative_to(p).as_posix() for f in p.rglob("*") if f.is_file()}
    assert kept == {"pom.xml", "src/main/java/a/b/Shop.java", "src/main/java/a/b/Old.java"}
    assert "caf\u00e9" in (p / "src/main/java/a/b/Old.java").read_text(encoding="utf-8")
    assert r["files"] == 3 and r["skipped"] == 5


def test_upload_with_one_top_folder(tmp_path):
    z = archive({"shop-main/pom.xml": POM, "shop-main/src/main/java/a/b/Shop.java": JAVA}, base=False)
    assert (unpack(z, "shop.zip", tmp_path, Limits())["project"] / "pom.xml").exists()


@pytest.mark.parametrize("name", ["../../evil.java", "/etc/evil.java", "a/../../evil.java", "C:/evil.java", "..\\evil.java"])
def test_upload_cannot_write_outside(tmp_path, name):
    up = tmp_path / "u" / "uploads"
    up.mkdir(parents=True)
    buf = archive({})
    with zipfile.ZipFile(buf, "a") as z:
        info = zipfile.ZipInfo("x")
        info.filename = name                                             # writestr would clean the name
        z.writestr(info, "x")
    buf.seek(0)
    with pytest.raises(Refused, match="unsafe path"):
        unpack(buf, "x.zip", up, Limits())
    assert list(tmp_path.rglob("*evil*")) == [] and list(up.iterdir()) == []


def test_upload_leaves_out_links(tmp_path):
    buf = archive({})
    with zipfile.ZipFile(buf, "a") as z:
        link = zipfile.ZipInfo("src/main/java/a/b/Passwd.java")
        link.create_system, link.external_attr = 3, 0o120777 << 16
        z.writestr(link, "/etc/passwd")
    buf.seek(0)
    p = unpack(buf, "x.zip", tmp_path, Limits())["project"]
    assert not (p / "src/main/java/a/b/Passwd.java").exists()


@pytest.mark.parametrize("entries, limits, message", [
    ({"src/main/resources/zeros.txt": b"\0" * (3 * 2 ** 20)}, Limits(unpacked_mb=2), "larger than 2 MB"),
    ({f"src/main/java/a/C{i}.java": "class C{}" for i in range(30)}, Limits(upload_files=20), "too many files"),
    ({"pom.xml": '<!DOCTYPE p [<!ENTITY a "aaaa">]><project>&a;</project>'}, Limits(), "XML entities"),
    ({"pom.xml": "<project>"}, Limits(), "not valid XML"),
])
def test_upload_limits(tmp_path, entries, limits, message):
    with pytest.raises(Refused, match=message):
        unpack(archive(entries), "x.zip", tmp_path, limits)
    assert list(tmp_path.iterdir()) == []


def test_upload_must_be_a_maven_project(tmp_path):
    with pytest.raises(Refused, match="not a .zip"):
        unpack(io.BytesIO(b"hello"), "x.zip", tmp_path, Limits())
    with pytest.raises(Refused, match="No pom.xml"):
        unpack(archive({"src/main/java/A.java": JAVA}, base=False), "x.zip", tmp_path, Limits())
    with pytest.raises(Refused, match="No Java sources"):
        unpack(archive({"pom.xml": POM}, base=False), "x.zip", tmp_path, Limits())


# ---------------------------------------------------------------------------- isolation
class FakeDocker:
    """Records docker commands and answers them; anything else must not be started."""

    def __init__(self, logs="", rc="0"):
        self.calls, self.logs, self.rc = [], logs, rc

    def __call__(self, cmd, **kw):
        assert cmd[0] == "docker", f"{cmd[0]} was started outside a container"
        self.calls.append(cmd[1:])
        out = {"wait": self.rc, "logs": self.logs}.get(cmd[1], "")
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def named(self, *start):
        return [c for c in self.calls if c[:len(start)] == list(start)]


@pytest.fixture
def docker(monkeypatch):
    fake = FakeDocker()
    monkeypatch.setenv("CODEBRIDGE_ISOLATION", "container")
    monkeypatch.setenv("CODEBRIDGE_MAVEN_MIRROR", "mirror-1")
    monkeypatch.setenv("CODEBRIDGE_TASK", "7")
    monkeypatch.setattr(subprocess, "run", fake)
    return fake


def test_maven_runs_in_a_locked_down_container(docker, tmp_path):
    docker.logs, docker.rc = ("[ERROR] /work/src/main/java/a/B.java:[3,1] boom\n@@SUREFIRE\nTests run: 4, Failures: 1, "
                              "Errors: 0, Skipped: 0\nrm -rf /\n@@END\n"), "1"
    p = runner.maven(tmp_path, "test")
    run = docker.named("run")[0]
    opts = " ".join(run)
    for must in ("--user 10001:10001", "--cap-drop ALL", "--security-opt no-new-privileges", "--pids-limit 512", "--memory 2g",
                 "--memory-swap 2g", "src=codebridge-m2-7,", "max-size=4m"):
        assert must in opts, must
    assert f"src={tmp_path.resolve()},dst=/project,readonly" in opts
    assert "docker.sock" not in opts and "-p" not in run and "--privileged" not in run
    net = run[run.index("--network") + 1]
    create = docker.named("network", "create")[0]
    assert "--internal" in create and create[-1] == net and "gateway_mode_ipv4=isolated" in " ".join(create)
    assert [c[-1] for c in docker.named("network", "connect")] == ["mirror-1"]
    assert docker.named("rm", "-f") and docker.named("network", "rm")
    assert p.returncode == 1 and "boom" in p.stdout and "SUREFIRE" not in p.stdout
    assert (tmp_path / "target/surefire-reports/sandbox.txt").read_text() == "Tests run: 4, Failures: 1, Errors: 0, Skipped: 0"


def test_a_hanging_build_is_stopped(docker, tmp_path, monkeypatch):
    def hang(cmd, **kw):
        if cmd[1] == "wait":
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        return FakeDocker.__call__(docker, cmd, **kw)
    monkeypatch.setattr(subprocess, "run", hang)
    p = runner.maven(tmp_path, "test", timeout=5)
    assert p.returncode == 124 and "no result within 5 s" in p.stderr and docker.named("rm", "-f")


def test_server_mode_never_uses_this_machines_jdk(docker, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "docker_available", lambda: False)
    monkeypatch.setattr(runner, "local_available", lambda: True)
    assert [runner.pick_mode(m) for m in runner.MODES] == [None, None, None]
    with pytest.raises(runner.SandboxError, match="never runs a project outside a container"):
        with runner.running_app("legacy", tmp_path, tmp_path, "local"):
            pass
    monkeypatch.delenv("CODEBRIDGE_MAVEN_MIRROR")
    with pytest.raises(runner.SandboxError, match="CODEBRIDGE_MAVEN_MIRROR"):
        runner.maven(tmp_path, "test")
    monkeypatch.delenv("CODEBRIDGE_ISOLATION")
    with pytest.raises(SystemExit, match="Refusing to start"):
        worker.main()


# ---------------------------------------------------------------------------- the worker
@pytest.fixture
def server(monkeypatch):
    data = tempfile.mkdtemp(prefix="cb")             # short: Windows paths end at 260 characters
    monkeypatch.setenv("CODEBRIDGE_DATA", data)
    monkeypatch.setenv("CODEBRIDGE_SERVER", "1")
    from codebridge.server import web
    monkeypatch.setattr(web, "_store", None)
    yield worker.store()
    shutil.rmtree(data, ignore_errors=True)


def run_queue(st):
    n = 0
    while task := st.claim():
        worker.run_task(task["id"])
        st.finish(task["id"], True)
        n += 1
    return n


def state(user, job):
    return job_result(build_graph(sqlite_checkpointer(UserSpace(user.id).checkpoints)), job_config(job))


def test_an_uploaded_project_goes_through_both_gates(server):
    u = server.sign_up("asha", PW)
    sp = UserSpace(u.id).create()
    p = unpack(archive({}), "shop.zip", sp.uploads, Limits())["project"]
    j = job_id()
    server.enqueue(u, j, "start", {"project_dir": str(p), "tests": False}, project=p.name)
    run_queue(server)
    res = state(u, j)
    gate1 = pending_interrupt(res)
    assert gate1["gate"] == 1 and res["meta"]["real"]
    yes = {"gate_key": worker.gate_key(res, gate1), "decision": {"approved": True, "reviewer": "asha"}}
    server.enqueue(u, j, "decide", yes, migration=True)
    run_queue(server)
    res = state(u, j)
    assert pending_interrupt(res)["gate"] == 2
    server.enqueue(u, j, "decide", yes)              # the old decision again: it must not approve gate 2
    run_queue(server)
    res = state(u, j)
    assert pending_interrupt(res)["gate"] == 2 and len(res["reviews"]) == 1
    server.enqueue(u, j, "decide", {"gate_key": worker.gate_key(res, pending_interrupt(res)),
                                    "decision": {"approved": True, "reviewer": "asha"}})
    run_queue(server)
    zipped = Path(state(u, j)["published"]["zip"])
    assert zipped.is_relative_to(sp.root) and "pom.xml" in zipfile.ZipFile(zipped).namelist()


def test_a_step_runs_in_its_own_process_and_failures_stay_private(server, capsys):
    u = server.sign_up("asha", PW)
    UserSpace(u.id).create()
    server.enqueue(u, job_id(), "start", {"project_dir": str(ROOT), "tests": False}, project="p")    # not the user's
    w = worker.Worker(server, Limits())
    assert w.step() and not w.step()
    t = server.last_task(u, server.jobs(u)[0]["id"])
    assert t["status"] == "failed" and "Code Bridge" not in t["message"] and "Traceback" not in t["message"]
    assert "not a project of this user" in next(w.logs.glob("task-*.log")).read_text()


def test_a_step_stops_before_the_disk_is_full(server, monkeypatch):
    monkeypatch.setattr(worker, "MIN_FREE", 2 ** 62)
    u = server.sign_up("asha", PW)
    server.enqueue(u, job_id(), "start", {"project_dir": "x", "tests": False}, project="p")
    assert worker.Worker(server, Limits()).step()
    assert "low on disk space" in server.last_task(u, server.jobs(u)[0]["id"])["message"]


# ---------------------------------------------------------------------------- the web side
@pytest.fixture
def client(server, monkeypatch):
    pytest.importorskip("starlette.testclient")
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route, WebSocketRoute
    from starlette.testclient import TestClient
    from streamlit.web.server.starlette.starlette_routes import _ensure_xsrf_cookie
    from codebridge.server import web

    async def ws(sock):
        await sock.accept("streamlit")
        await sock.send_text("hello")

    async def health(request):
        r = PlainTextResponse("ok")
        _ensure_xsrf_cookie(request, r)      # as Streamlit's own health route does
        return r
    monkeypatch.setenv("CODEBRIDGE_SIGNUP_CODE", "let-me-in")
    inner = Starlette(routes=[*web.ROUTES, Route("/", lambda r: PlainTextResponse("the app")),
                              Route("/media/x", lambda r: PlainTextResponse("a file")), Route("/_stcore/health", health),
                              WebSocketRoute("/_stcore/stream", ws)],
                      middleware=[Middleware(web.RequireSession)])
    return TestClient(inner, base_url="https://codebridge.example", follow_redirects=False)


def test_nothing_is_reachable_without_signing_in(client):
    from starlette.websockets import WebSocketDisconnect
    r = client.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert client.get("/media/x").status_code == 401 and client.get("/_stcore/upload_file/1/2").status_code == 401
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/_stcore/stream"):
            pass
    assert client.get("/healthz").text == "ok"
    assert client.head("/login").status_code == 200 and client.head("/signup").status_code == 200   # not a failed sign-in


def test_sign_up_sets_a_safe_cookie(client):
    from starlette.websockets import WebSocketDisconnect
    form = {"name": "asha", "password": PW}
    assert "Wrong sign-up code" in client.post("/signup", data={**form, "code": "guess"}).text
    other = client.post("/signup", data={**form, "code": "let-me-in"}, headers={"origin": "https://evil.example"})
    assert other.status_code == 403
    r = client.post("/signup", data={**form, "code": "let-me-in"}, headers={"origin": "https://codebridge.example"})
    cookie = r.headers["set-cookie"].lower()
    assert r.status_code == 303 and all(x in cookie for x in ("httponly", "secure", "samesite=lax"))
    page = client.get("/")
    assert page.text == "the app" and page.headers["x-frame-options"] == "DENY"
    assert "__host-" in cookie and "domain=" not in cookie                # no neighbour can replace it
    ours = page_protocols(client)
    with client.websocket_connect("wss://codebridge.example/_stcore/stream", ours) as sock:
        assert sock.receive_text() == "hello"
    with pytest.raises(WebSocketDisconnect):                              # another site using the visitor's cookie
        with client.websocket_connect("wss://codebridge.example/_stcore/stream", ours, headers={"origin": "https://evil.example"}):
            pass
    assert "let-me-in" not in client.get("/signup").text                  # the code is never sent to the browser
    bad = client.post("/login", data={"name": "<script>alert(1)</script>", "password": "x"})
    assert bad.status_code == 401 and "<script>" not in bad.text


def page_protocols(client) -> list[str]:
    """What our page sends with the websocket: Streamlit's name and the token from its cookie."""
    client.get("/_stcore/health")
    return ["streamlit", client.cookies["_streamlit_xsrf"]]


def test_behind_a_proxy_that_hides_the_address(client, server, monkeypatch):
    """GitHub Codespaces sends every request with Host and Origin "localhost", also those another site caused."""
    from starlette.websockets import WebSocketDisconnect
    from streamlit.web.server.starlette.starlette_app_utils import generate_xsrf_token_string
    form = {"name": "asha", "password": PW, "code": "let-me-in"}
    seen = {"host": "localhost:8080", "origin": "https://localhost"}
    assert client.post("/signup", data=form, headers=seen).status_code == 403            # only in a codespace
    monkeypatch.setenv("CODEBRIDGE_CODESPACES", "1")
    for site in ("same-site", "cross-site"):                                             # the browser still tells
        assert client.post("/signup", data=form, headers={**seen, "sec-fetch-site": site}).status_code == 403
    assert client.post("/signup", data=form, headers={**seen, "sec-fetch-site": "same-origin"}).status_code == 303

    def connects(protocols, cookies=None) -> bool:
        try:
            with client.websocket_connect("wss://codebridge.example/_stcore/stream", protocols, headers={**seen, **(cookies or {})}):
                return True
        except WebSocketDisconnect:
            return False
    assert connects([*page_protocols(client), "an-earlier-session"])
    made_up = generate_xsrf_token_string(b"0" * 16)
    assert not connects([]) and not connects(["streamlit"]) and not connects(["streamlit", "x"])
    assert not connects(["streamlit", made_up])
    session = client.cookies["__Host-codebridge_session"]                # a neighbour can add this cookie, but not that one
    assert not connects(["streamlit", made_up], {"cookie": f"__Host-codebridge_session={session}; _streamlit_xsrf={made_up}"})
    server.sign_up("bela", PW)
    assert client.post("/login", data={"name": "bela", "password": PW}, headers=seen).status_code == 303
    assert client.cookies["__Host-codebridge_session"] != session
    theirs = page_protocols(client)
    client.cookies.set("__Host-codebridge_session", session, domain="codebridge.example", path="/")
    assert not connects(theirs)                                          # one user's token does not fit another's session
    assert connects(page_protocols(client))


def test_limits_per_address_can_be_raised(tmp_path):
    many = Store(tmp_path / "s.sqlite", Limits(signups_per_address=7, failures_per_address=2))
    for i in range(7):
        many.sign_up(f"user{i}", PW, "10.0.0.1")
    with pytest.raises(Refused, match="Too many new accounts"):
        many.sign_up("user7", PW, "10.0.0.1")
    for _ in range(2):
        with pytest.raises(Refused, match="Wrong"):
            many.sign_in("user1", "wrong password", "10.0.0.1")
    with pytest.raises(Refused, match="Too many attempts"):
        many.sign_in("user2", PW, "10.0.0.1")


# ---------------------------------------------------------------------------- two users in the app
def test_two_users_see_only_their_own_work(server, monkeypatch):
    pytest.importorskip("streamlit.testing.v1")
    import streamlit
    from streamlit.testing.v1 import AppTest

    from codebridge.server import ui
    users = {n: server.sign_up(n, PW, n) for n in ("asha", "ben")}
    tokens = {n: server.new_session(u.id) for n, u in users.items()}
    current = {}
    monkeypatch.setattr(ui, "session_token", lambda: tokens.get(current.get("name")))
    streamlit.cache_resource.clear()

    def run(at, name):
        current["name"] = name
        return at.run()

    def app():
        return AppTest.from_file(str(ROOT / "app.py"), default_timeout=120)

    at = run(app(), None)
    assert "signed out" in at.info[0].value and not at.button             # no session: nothing but the notice

    a = run(app(), "asha")
    assert not a.exception and "asha" in a.sidebar.markdown[0].value
    a.sidebar.selectbox[0].select("banking")
    a.sidebar.selectbox[1].select("small")
    next(b for b in a.sidebar.button if b.label == "Generate").click()
    run(a, "asha")
    assert not a.exception and [t.label for t in a.tabs] == ["Generated project", "Analysis vs ground truth", "Migration pipeline"]
    a.checkbox(key="run_maven").uncheck()
    a.button(key="start_job").click()
    run(a, "asha")
    assert not a.exception and "in the queue" in a.main.info[0].value and a.button(key="start_job").disabled
    assert run_queue(server) == 1
    run(a, "asha")
    assert "gate 1" in a.main.info[0].value

    b = run(app(), "ben")                                                 # ben: no projects, no jobs
    assert not b.exception and not [s for s in b.sidebar.selectbox if s.key in ("existing_project", "pick_job")]

    next(t for t in a.main.text_input if t.label == "Reviewer name").set_value("A")
    a.button(key="approve").click()
    run(a, "asha")
    run_queue(server)
    run(a, "asha")
    assert not a.exception and "gate 2" in a.main.info[0].value
    assert server.migrations_left(users["asha"]) == 4 and server.migrations_left(users["ben"]) == 5

    again = run(app(), "asha")                                            # a new browser, after a restart of the page
    again.button(key="open_job").click()
    run(again, "asha")
    assert not again.exception and "gate 2" in again.main.info[0].value

    server.sign_out(tokens["asha"])
    run(a, "asha")
    assert "signed out" in a.main.info[0].value and not a.button
    streamlit.cache_resource.clear()


def test_the_deployment_builds_the_images_the_runner_starts():
    compose = (ROOT / "deploy/compose.yaml").read_text(encoding="utf-8")
    for image in runner.IMAGES.values():
        assert f"image: {image}" in compose
    limits = {k for k in Limits.__dataclass_fields__ if f"CODEBRIDGE_{k.upper()}=" in
              (ROOT / "deploy/env.example").read_text(encoding="utf-8")}
    assert limits and all(f"CODEBRIDGE_{k.upper()}: ${{CODEBRIDGE_{k.upper()}:-{getattr(Limits(), k)}}}" in compose for k in limits)


def test_limits_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("CODEBRIDGE_MIGRATIONS_PER_DAY", "2")
    assert Limits.from_env() == Limits(migrations_per_day=2)
