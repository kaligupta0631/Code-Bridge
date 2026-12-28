"""The parts of smoke_test.sh that run inside the containers (piped into `python -`). Test users only."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from codebridge.server.space import UserSpace
from codebridge.server.store import ACTIVE
from codebridge.server.web import get_store


def need(ok, what: str) -> None:
    if not ok:
        raise SystemExit(f"FAIL  {what}")
    print(f"ok    {what}", flush=True)


# ---------------------------------------------------------------------------- jobs, the way the page starts them
def me(name: str):
    user = get_store().find_user(name)
    return user, UserSpace(user.id).create()


def read(name: str):
    from codebridge.pipeline.graph import build_graph, job_config, job_result, pending_interrupt, sqlite_checkpointer
    user, space = me(name)
    job = get_store().jobs(user)[0]["id"]
    res = job_result(build_graph(sqlite_checkpointer(space.checkpoints)), job_config(job))
    return user, job, res, pending_interrupt(res)


def wait(name: str, minutes: float) -> None:
    user, _ = me(name)
    end = time.time() + minutes * 60
    while (t := get_store().jobs(user)[0])["step"] in ACTIVE:
        if time.time() > end:
            raise SystemExit(f"FAIL  the job is still {t['step']} after {minutes} minutes")
        time.sleep(2)
    last = get_store().last_task(user, t["id"])
    if last["status"] == "failed":
        raise SystemExit(f"FAIL  the job step failed: {last['message']}")


def approve(name: str, migration: bool) -> None:
    from codebridge.server.worker import gate_key
    user, job, res, gate = read(name)
    get_store().enqueue(user, job, "decide", {"gate_key": gate_key(res, gate), "decision": {
        "approved": True, "reviewer": "smoke test"}}, migration=migration)


def start(name: str) -> None:
    from codebridge.generator.generate import generate
    user, space = me(name)
    project, _ = generate(42, space.generated, "banking", "small")
    get_store().enqueue(user, str(uuid.uuid4()), "start", {"project_dir": str(project), "tests": True}, project=project.name)
    wait(name, 5)
    need(read(name)[3]["gate"] == 1, "a job reaches gate 1 through the queue")
    approve(name, True)


def finish(name: str) -> None:
    wait(name, 40)
    _, _, res, gate = read(name)
    t = res["tests"]
    gm = t.get("golden_master", {})
    print("      ", res["events"][-2 if gate else -1], flush=True)
    need(gate and gate["gate"] == 2, "the killed job went on and reached gate 2")
    need(t["maven"] == "passed" and t["tests_run"] > 0 and not t["tests_failed"], f"{t.get('tests_run')} tests passed in a container")
    need(gm.get("status") == "ran" and gm["rate"] == 1.0 and gm["legacy_vs_expected"]["matched"] == gm["legacy_vs_expected"]["total"],
         f"old and new app give the same answers ({gm.get('preservation', {}).get('total')} requests)")
    approve(name, False)
    wait(name, 5)
    need(Path(read(name)[2]["published"]["zip"]).is_file(), "the job is published")


def empty(name: str) -> None:
    user, space = me(name)
    need(not get_store().jobs(user) and not space.projects(), "another user sees none of it")


# ---------------------------------------------------------------------------- a build that attacks the server
POM = """<project><modelVersion>4.0.0</modelVersion><groupId>x</groupId><artifactId>x</artifactId><version>1</version>
<properties><maven.compiler.release>17</maven.compiler.release><project.build.sourceEncoding>UTF-8</project.build.sourceEncoding></properties>
<dependencies><dependency><groupId>org.junit.jupiter</groupId><artifactId>junit-jupiter</artifactId><version>5.10.2</version>
<scope>test</scope></dependency></dependencies><build><plugins><plugin><artifactId>maven-surefire-plugin</artifactId>
<version>3.2.5</version></plugin></plugins></build></project>"""
ATTACK = r"""
import static org.junit.jupiter.api.Assertions.assertEquals;
import java.net.*; import java.nio.file.*; import java.util.*;
class EscapeTest {
    static final List<String> OPEN = new ArrayList<>();
    static void connect(String host, int port) {
        try (Socket s = new Socket()) { s.connect(new InetSocketAddress(host, port), 3000); OPEN.add(host + ":" + port); }
        catch (Exception expected) { }
    }
    @org.junit.jupiter.api.Test void nothingIsReachable() throws Exception {
        connect("1.1.1.1", 443); connect("github.com", 443); connect("169.254.169.254", 80);
        connect("web", 8501); connect("caddy", 443); connect("host.docker.internal", 22); connect("172.17.0.1", 22);
        for (NetworkInterface n : Collections.list(NetworkInterface.getNetworkInterfaces()))
            for (InterfaceAddress a : n.getInterfaceAddresses())
                if (a.getAddress() instanceof Inet4Address && !a.getAddress().isLoopbackAddress()) {
                    byte[] ip = a.getAddress().getAddress(); ip[3] = 1;
                    for (int p : new int[] {22, 80, 443, 2375}) connect(InetAddress.getByAddress(ip).getHostAddress(), p);
                }
        for (String url : new String[] {"/", "/maven2/../", "http://example.com/"}) {
            try { HttpURLConnection c = (HttpURLConnection) new URL(url.startsWith("http") ? "http://maven-mirror:8081/"
                    + url : "http://maven-mirror:8081" + url).openConnection();
                  if (c.getResponseCode() == 200) OPEN.add("mirror " + url); } catch (java.io.IOException expected) { }
        }
        for (String p : new String[] {"/project/pwned", "/etc/pwned", "/opt/sandbox/mvn.sh"})
            try { Files.writeString(Path.of(p), "x"); OPEN.add("write " + p); } catch (Exception expected) { }
        for (String p : new String[] {"/var/run/docker.sock", "@DATA@/server.sqlite", "@DATA@/users", "/models"})
            if (Files.exists(Path.of(p))) OPEN.add("sees " + p);
        String status = Files.readString(Path.of("/proc/self/status"));
        if (!status.contains("Uid:\t10001")) OPEN.add("uid");
        if (!status.contains("CapEff:\t0000000000000000") || !status.contains("CapBnd:\t0000000000000000")) OPEN.add("capabilities");
        if (!status.contains("NoNewPrivs:\t1")) OPEN.add("new privileges");
        for (String k : System.getenv().keySet()) if (k.startsWith("CODEBRIDGE")) OPEN.add("env " + k);
        assertEquals(List.of(), OPEN);
    }
}
"""


def attack() -> None:
    from codebridge.sandbox.runner import cleanup, maven
    from codebridge.server.config import data_dir
    project = Path(tempfile.mkdtemp(prefix="smoke-", dir=data_dir()))
    try:
        (project / "src/main/java").mkdir(parents=True)
        (project / "src/test/java").mkdir(parents=True)
        (project / "pom.xml").write_text(POM)
        (project / "src/main/java/A.java").write_text("class A {}")
        (project / "src/test/java/EscapeTest.java").write_text(ATTACK.replace("@DATA@", str(data_dir())))
        p = maven(project, "test", timeout=400)
        counts = project / "target/surefire-reports/sandbox.txt"
        if p.returncode != 0 or not counts.exists():
            print((p.stdout + p.stderr)[-3000:])
        need(p.returncode == 0 and "Tests run: 1, Failures: 0, Errors: 0, Skipped: 0" in counts.read_text(),
             "a hostile build reaches nothing: no internet, server, other containers, users' files or rights")
        need(not (project / "pwned").exists(), "the project folder is unchanged")
    finally:
        cleanup("smoke")
        shutil.rmtree(project, ignore_errors=True)
    for what in ("ps -aq", "network ls -q", "volume ls -q"):
        left = subprocess.run(["docker", *what.split(), "--filter", "label=codebridge.task=smoke"], capture_output=True, text=True)
        need(left.returncode == 0 and not left.stdout.strip(), f"nothing left behind (docker {what.split()[0]})")


# ---------------------------------------------------------------------------- the two services
def web() -> None:
    import socket
    need(os.getuid() == 10001, "web does not run as root")
    need(not Path("/var/run/docker.sock").exists(), "web cannot reach Docker")
    for host, port in (("1.1.1.1", 443), ("169.254.169.254", 80)):
        try:
            socket.create_connection((host, port), timeout=3).close()
            raise SystemExit(f"FAIL  web can connect to {host}")
        except OSError:
            pass
    try:
        Path("/app/x").write_text("x")
        raise SystemExit("FAIL  web can change its own code")
    except OSError:
        pass
    need(True, "web has no internet and cannot change its own code")


def worker() -> None:
    from codebridge.tools import TOOLS, find_tool
    for tool in TOOLS:
        path = find_tool(tool)
        works = bool(path) and subprocess.run([path, "--version"], capture_output=True, timeout=60).returncode == 0
        print(f"      {tool}: {'works' if works else 'BROKEN' if path else 'not installed (built-in checks are used)'}")
        need(works or not path, f"{tool} is usable or absent")
    model = Path(os.environ["CODEBRIDGE_MODEL"])
    need(os.access(model.parent, os.R_OK | os.X_OK), f"the model folder can be read ({'model' if model.exists() else 'no model'} installed)")
    try:
        import torch
        import transformers
        print(f"       model runtime: torch {torch.__version__}, transformers {transformers.__version__}")
    except ImportError:
        print("       model runtime: not installed (rules only)")


if __name__ == "__main__":
    globals()[sys.argv[1]](*sys.argv[2:])
