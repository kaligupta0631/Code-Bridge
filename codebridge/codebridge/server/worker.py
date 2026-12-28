"""The backend: takes jobs from the queue and runs the pipeline.   python -m codebridge.server.worker

Every step runs in a process of its own with a time limit, so a crash, a hang or a memory leak in one user's
job ends with that job. Project code (Maven builds, tests, the apps) only runs in the locked-down containers of
sandbox/runner.py. The pipeline saves its state after every agent, so after a server restart a job goes on
from the last saved step."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from ..sandbox.runner import cleanup, docker_available, ensure_image, isolated
from .config import Limits, data_dir
from .space import UserSpace
from .store import Store

POLL = 2.0
MIN_FREE = 2 * 2 ** 30       # stop a step rather than let a build fill the server's disk
KEEP_LOGS = 500


def store() -> Store:
    return Store(data_dir() / "server.sqlite")


def gate_key(values: dict, payload: dict) -> list:
    """Names one appearance of one gate, so a decision can never land on a later gate."""
    return [payload["gate"], len(values.get("events", []))]


# ---------------------------------------------------------------------------- one step, in its own process
def run_task(task_id: int) -> None:
    """Safe to run again after a crash: it continues from the last checkpoint and never decides a gate twice."""
    from ..pipeline.graph import Command, build_graph, job_config, sqlite_checkpointer
    task = store().task(task_id)
    space, p = UserSpace(task["user_id"]), task["payload"]
    graph = build_graph(sqlite_checkpointer(space.checkpoints))
    cfg = job_config(task["job_id"])
    snap = graph.get_state(cfg)
    if task["kind"] == "decide" and snap.interrupts:
        if gate_key(snap.values, snap.interrupts[0].value) == p["gate_key"]:
            graph.invoke(Command(resume=p["decision"]), cfg)
    elif snap.next and not snap.interrupts:
        graph.invoke(None, cfg)                      # stopped mid-run
    elif task["kind"] == "start" and not snap.values:
        project = space.project(p["project_dir"])
        staging, output = space.job_dirs(task["job_id"], project.name)
        gt = project / "ground_truth.json"           # generated here; uploads cannot bring one
        graph.invoke({"project_dir": str(project), "staging_dir": str(staging), "output_dir": str(output),
                      "meta": json.loads(gt.read_text(encoding="utf-8"))["meta"] if gt.exists() else {},
                      "run_maven": bool(p["tests"]), "run_sandbox": "docker" if p["tests"] else "off",
                      "events": []}, cfg)


# ---------------------------------------------------------------------------- the loop
class Worker:
    def __init__(self, st: Store, limits: Limits):
        self.store, self.limits, self.stop = st, limits, threading.Event()
        self.logs = data_dir() / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)

    def step(self) -> bool:
        """Run one queued task, if there is one."""
        task = self.store.claim()
        if task is None:
            return False
        env = {**os.environ, "CODEBRIDGE_TASK": str(task["id"]),
               "CODEBRIDGE_SANDBOX_CACHE": str(UserSpace(task["user_id"]).root / "recordings")}
        log = self.logs / f"task-{task['id']}.log"
        with open(log, "w", encoding="utf-8") as fh:
            proc = subprocess.Popen([sys.executable, "-m", "codebridge.server.worker", "--task", str(task["id"])],
                                    stdout=fh, stderr=subprocess.STDOUT, env=env, start_new_session=os.name != "nt")
            message = self._wait(proc)
        if message is None:                          # the server is stopping: recover() queues the task again
            return False
        self._clean(task)
        # the reason is in the log for the owner; the user sees no paths or traces
        self.store.finish(task["id"], not message, message)
        print(f"task {task['id']} ({task['kind']}): {message or 'done'}", flush=True)
        for old in sorted(self.logs.glob("task-*.log"), key=lambda p: p.stat().st_mtime)[:-KEEP_LOGS]:
            old.unlink(missing_ok=True)
        return True

    def _wait(self, proc: subprocess.Popen) -> str | None:
        end = time.monotonic() + self.limits.task_minutes * 60
        while proc.poll() is None:
            if shutil.disk_usage(data_dir()).free < MIN_FREE:
                self._kill(proc)
                return "Stopped: the server is low on disk space. Ask its owner."
            if self.stop.is_set() or time.monotonic() > end:
                self._kill(proc)
                return None if self.stop.is_set() else (f"Stopped after {self.limits.task_minutes} minutes, "
                                                        "the time limit for one step.")
            time.sleep(0.5)
        return "" if proc.returncode == 0 else "This step failed. The project may use something CodeBridge cannot read."

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        if os.name == "nt":
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()

    @staticmethod
    def _clean(task: dict) -> None:
        if isolated():
            try:
                cleanup(str(task["id"]))
            except (OSError, subprocess.SubprocessError) as ex:
                print(f"cleanup of task {task['id']}: {ex}", flush=True)

    def loop(self) -> None:
        while not self.stop.is_set():
            try:
                busy = self.step()
            except Exception:                        # one bad task must not end the service
                traceback.print_exc()
                busy = False
            if not busy:
                self.stop.wait(POLL)


def main() -> None:
    if not isolated():
        raise SystemExit("Refusing to start: users' projects would run on this machine. Set CODEBRIDGE_ISOLATION=container.")
    if not docker_available():
        raise SystemExit("Refusing to start: Docker does not answer. Is the Docker socket mounted, with the right group?")
    cleanup()                                        # left by a crash or a power cut
    for kind in ("modern", "legacy"):
        ensure_image(kind)
    st, limits = store(), Limits.from_env()
    again, failed = st.recover()
    print(f"worker ready; {again} interrupted task(s) queued again, {failed} given up", flush=True)
    worker = Worker(st, limits)
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: worker.stop.set())
    alive = data_dir() / "worker.alive"
    threads = [threading.Thread(target=worker.loop) for _ in range(int(os.environ.get("CODEBRIDGE_WORKERS", "1")))]
    for t in threads:
        t.start()
    while not worker.stop.wait(10):
        alive.write_text(str(time.time()))           # read by the health check and shown in the app
    for t in threads:
        t.join()


def alive(max_age: float = 60) -> bool:
    try:
        return time.time() - float((data_dir() / "worker.alive").read_text()) < max_age
    except (OSError, ValueError):
        return False


if __name__ == "__main__":
    if sys.argv[1:2] == ["--task"]:
        run_task(int(sys.argv[2]))
    elif sys.argv[1:] == ["--health"]:
        raise SystemExit(0 if alive() else 1)
    else:
        main()
