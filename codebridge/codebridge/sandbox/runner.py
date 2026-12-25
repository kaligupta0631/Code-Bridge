"""Run a legacy or migrated project with a seeded H2 database (FR-V4).

Docker (preferred): the legacy project is built and run on JDK 8 with Jetty 9.4, the migrated one on
JDK 17 with Spring Boot, one container at a time, each capped at 2 GB and published on 127.0.0.1 only.
Local (fallback): the same steps on this machine's JDK and Maven, with the Jetty runner, H2 and Jersey
jars fetched into the local Maven repository.

Both load the app's own schema.sql and then the golden-master seed.sql into a fresh H2 file database.
"""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

DOCKER_DIR = Path(__file__).parent / "docker"
IMAGE_VERSION = "2"   # bump when a Dockerfile or run.sh changes
IMAGES = {"legacy": f"codebridge-sandbox-legacy:{IMAGE_VERSION}", "modern": f"codebridge-sandbox-modern:{IMAGE_VERSION}"}
DOCKERFILES = {"legacy": "legacy.Dockerfile", "modern": "modern.Dockerfile"}
MEMORY, CPUS = "2g", "2"
JETTY = "org.eclipse.jetty:jetty-runner:9.4.57.v20241219"
H2 = "com.h2database:h2:2.2.224"
JERSEY = [f"com.sun.jersey:{a}:1.19.4" for a in ("jersey-core", "jersey-server", "jersey-servlet")] + [
    "javax.ws.rs:jsr311-api:1.1.1"]
# Local mode only: JDK 11+ no longer ships JAXB, which Jersey 1.x needs (the Docker image runs JDK 8).
JAXB = ["javax.xml.bind:jaxb-api:2.3.1", "javax.activation:javax.activation-api:1.2.0"]
BUILD_TIMEOUT, START_TIMEOUT = 900, 300
MODES = ("auto", "docker", "local")


class SandboxError(RuntimeError):
    def __init__(self, msg: str, log: str = ""):
        super().__init__(msg)
        self.log = log


@dataclass
class App:
    kind: str
    mode: str
    base_url: str
    log: callable = field(repr=False, default=lambda: "")


def digest(text: str, key_lines: int = 30, tail: int = 40) -> str:
    """Errors and warnings from anywhere in an app log (stack frames dropped), then its last lines."""
    lines = text.splitlines()
    keys = [ln for ln in lines if re.search(r"Exception|Caused by|ERROR|WARN|SANDBOX", ln)
            and not ln.lstrip().startswith("at ") and "scanned from multiple locations" not in ln][:key_lines]
    return "\n".join(keys + ["..."] + lines[-tail:]) if keys else "\n".join(lines[-tail:])


def _run(cmd, timeout=60, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, **kw)


def docker_available() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return _run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=20).returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _mvn() -> str | None:
    return shutil.which("mvn") or shutil.which("mvn.cmd")


def local_available() -> bool:
    return bool(shutil.which("java") and _mvn())


def pick_mode(mode: str = "auto") -> str | None:
    """The runner to use, or None when neither Docker nor a local JDK with Maven is there."""
    if mode not in MODES:
        raise ValueError(f"unknown sandbox mode {mode!r}; use one of {', '.join(MODES)}")
    if mode in ("auto", "docker") and docker_available():
        return "docker"
    if mode in ("auto", "local") and local_available():
        return "local"
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_http(url: str, timeout: float, alive=lambda: True) -> None:
    """Wait until anything answers HTTP at url (a 404 counts: the app is up)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not alive():
            raise SandboxError("the app stopped before it answered")
        try:
            urllib.request.urlopen(url, timeout=5).close()
            return
        except urllib.error.HTTPError:
            return
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(2)
    raise SandboxError(f"no answer at {url} within {timeout:.0f} s")


# ----------------------------------------------------------------------------
# Docker
# ----------------------------------------------------------------------------
def ensure_image(kind: str, log=print) -> str:
    image = IMAGES[kind]
    if _run(["docker", "image", "inspect", image], timeout=30).returncode != 0:
        log(f"building sandbox image {image} (first run only)")
        p = _run(["docker", "build", "-q", "-t", image, "-f", str(DOCKER_DIR / DOCKERFILES[kind]), str(DOCKER_DIR)],
                 timeout=BUILD_TIMEOUT)
        if p.returncode != 0:
            raise SandboxError(f"docker build of {image} failed", p.stdout + p.stderr)
    return image


def maven_repo() -> Path:
    repo = Path(os.environ.get("CODEBRIDGE_M2_REPO", Path.home() / ".m2" / "repository"))
    repo.mkdir(parents=True, exist_ok=True)
    return repo


def docker_run_command(kind: str, name: str, project: Path, gm_dir: Path, m2: Path) -> list[str]:
    """One container per app: 2 GB, 2 CPUs, project and seed read-only, port bound to 127.0.0.1."""
    return ["docker", "run", "-d", "--name", name, "--memory", MEMORY, "--memory-swap", MEMORY, "--cpus", CPUS,
            "-p", "127.0.0.1::8080",
            "--mount", f"type=bind,src={Path(project).resolve()},dst=/project,readonly",
            "--mount", f"type=bind,src={Path(gm_dir).resolve()},dst=/gm,readonly",
            "--mount", f"type=bind,src={m2.resolve()},dst=/root/.m2/repository",
            IMAGES[kind]]


def docker_maven_test(project: str | Path, timeout: int = 1500) -> subprocess.CompletedProcess:
    """`mvn test` on the migrated code's target JDK (17) in the modern image, capped like the app runs.
    The project is the staging copy (output), mounted read-write for target/; the Maven repository is shared."""
    ensure_image("modern")
    return _run(["docker", "run", "--rm", "--memory", MEMORY, "--memory-swap", MEMORY, "--cpus", CPUS,
                 "--mount", f"type=bind,src={Path(project).resolve()},dst=/work",
                 "--mount", f"type=bind,src={maven_repo().resolve()},dst=/root/.m2/repository",
                 "-w", "/work", "--entrypoint", "mvn", IMAGES["modern"], "-q", "-B", "test"], timeout=timeout)


@contextmanager
def _docker_app(kind: str, project: Path, gm_dir: Path, log=print):
    ensure_image(kind, log)
    name = f"codebridge-{kind}-{uuid.uuid4().hex[:8]}"
    p = _run(docker_run_command(kind, name, project, gm_dir, maven_repo()), timeout=120)
    if p.returncode != 0:
        raise SandboxError(f"docker run failed: {p.stderr.strip()[:300]}")

    def logs() -> str:
        q = _run(["docker", "logs", name], timeout=60)
        return digest(q.stdout + q.stderr)

    def alive() -> bool:
        q = _run(["docker", "inspect", "-f", "{{.State.Running}}", name], timeout=30)
        return q.stdout.strip() == "true"

    try:
        port = _run(["docker", "port", name, "8080"], timeout=30).stdout.strip().splitlines()[0].rsplit(":", 1)[1]
        base = f"http://127.0.0.1:{port}"
        log(f"{kind} app building and starting in Docker ({IMAGES[kind]})")
        try:
            wait_http(base + "/", BUILD_TIMEOUT + START_TIMEOUT, alive)
        except SandboxError as ex:
            raise SandboxError(f"{kind} app did not start: {ex}", logs()) from None
        yield App(kind, "docker", base, logs)
    finally:
        _run(["docker", "rm", "-f", name], timeout=60)


# ----------------------------------------------------------------------------
# local JDK
# ----------------------------------------------------------------------------
def local_jar(coords: str) -> Path:
    """Path of a jar in the local Maven repository, fetched with dependency:get when missing."""
    g, a, v = coords.split(":")
    jar = maven_repo() / Path(*g.split(".")) / a / v / f"{a}-{v}.jar"
    if not jar.exists():
        p = _run([_mvn(), "-q", "-B", "dependency:get", f"-Dartifact={coords}", "-Dtransitive=false"],
                 timeout=BUILD_TIMEOUT)
        if p.returncode != 0 or not jar.exists():
            raise SandboxError(f"could not fetch {coords}", p.stdout + p.stderr)
    return jar


def _build_local(work: Path, log) -> None:
    p = _run([_mvn(), "-q", "-B", "-DskipTests", "package"], timeout=BUILD_TIMEOUT, cwd=work)
    if p.returncode != 0:
        raise SandboxError("Maven build failed", (p.stdout + p.stderr)[-4000:])


def _load_db(url: str, h2: Path, scripts: list[Path]) -> None:
    for script in scripts:
        if script.exists():
            p = _run(["java", "-cp", str(h2), "org.h2.tools.RunScript", "-url", url, "-user", "sa",
                      "-script", str(script)], timeout=120)
            if p.returncode != 0:
                raise SandboxError(f"loading {script.name} failed", p.stdout + p.stderr)


def _start(cmd: list[str], out, cwd) -> subprocess.Popen:
    """Start an app in its own process group, so _stop() can end it together with its children."""
    kw = {} if os.name == "nt" else {"start_new_session": True}
    return subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, cwd=cwd, **kw)


def _stop(proc: subprocess.Popen) -> None:
    """Stop an app and every process it started. On Windows `java` on the PATH is often Oracle's
    launcher stub, which runs the real JVM as a child: ending only the stub would leave the app running."""
    if proc.poll() is None:
        if os.name == "nt":
            _run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], timeout=30)
        else:
            import signal
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


@contextmanager
def _local_app(kind: str, project: Path, gm_dir: Path, log=print):
    tmp = Path(tempfile.mkdtemp(prefix=f"codebridge-{kind}-"))
    proc = None
    try:
        work = tmp / "work"
        shutil.copytree(project, work, ignore=shutil.ignore_patterns("target"))
        log(f"{kind} app: building with local Maven")
        _build_local(work, log)
        h2 = local_jar(H2)
        db = f"jdbc:h2:{(tmp / 'db').as_posix()};MODE=MySQL"
        _load_db(db, h2, [work / "src/main/resources/schema.sql", Path(gm_dir) / "seed.sql"])
        port = _free_port()
        props = ["-Xmx512m", f"-Ddb.url={db}", "-Ddb.user=sa", "-Ddb.pass=", f"-Daudit.file={tmp / 'audit.log'}"]
        if kind == "legacy":
            app = next(d.parent for d in (work / "target").glob("*/WEB-INF") if d.is_dir())
            for coords in JERSEY + JAXB:
                shutil.copy(local_jar(coords), app / "WEB-INF" / "lib")
            cmd = ["java", *props, "-cp", os.pathsep.join([str(local_jar(JETTY)), str(h2)]),
                   "-Dorg.eclipse.jetty.util.log.class=org.eclipse.jetty.util.log.StdErrLog",
                   "org.eclipse.jetty.runner.Runner", "--host", "127.0.0.1", "--port", str(port), "--path", "/", str(app)]
        else:
            jar = sorted((work / "target").glob("*.jar"))[0]
            cmd = ["java", *props, "-jar", str(jar), f"--server.port={port}", "--server.address=127.0.0.1",
                   f"--spring.datasource.url={db}", "--spring.datasource.username=sa", "--spring.datasource.password=",
                   "--spring.sql.init.mode=never"]
        log_file = tmp / "app.log"
        with open(log_file, "w") as fh:
            proc = _start(cmd, fh, work)

        def logs() -> str:
            return digest(log_file.read_text(errors="replace"))

        base = f"http://127.0.0.1:{port}"
        log(f"{kind} app starting on the local JDK")
        try:
            wait_http(base + "/", START_TIMEOUT, lambda: proc.poll() is None)
        except SandboxError as ex:
            raise SandboxError(f"{kind} app did not start: {ex}", logs()) from None
        yield App(kind, "local", base, logs)
    finally:
        if proc:
            _stop(proc)
        shutil.rmtree(tmp, ignore_errors=True)


@contextmanager
def running_app(kind: str, project: str | Path, gm_dir: str | Path, mode: str, log=print):
    """Build and start `project` (kind legacy|modern) with the seed in gm_dir; yields an App."""
    if kind not in IMAGES:
        raise ValueError(f"kind must be legacy or modern, not {kind!r}")
    runner = _docker_app if mode == "docker" else _local_app
    with runner(kind, Path(project), Path(gm_dir), log) as app:
        yield app
