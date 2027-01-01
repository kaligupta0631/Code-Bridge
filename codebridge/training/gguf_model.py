"""Runs the second model (FR-M4, train_qwen_kaggle.py) on the laptop: a 4-bit GGUF file and llama.cpp.

For the comparison with CodeT5+ only (training/evaluate_model.py --model <folder with a .gguf file>); the
application does not use it. llama.cpp's own server is started on 127.0.0.1 for the time of the evaluation,
offline, and stopped afterwards. Nothing leaves the laptop.

The drafts pass the same steps as CodeT5+'s: greedy, a draft must end within the limit, an INSERT gets one `?`
per column (close_placeholders, fill_placeholders), then UnitModel's parse check and the compile check.
llama.cpp's own copy look-ahead (--spec-type ngram-simple) is not used: on the reference laptop it took 23 to 24 s
for three units instead of 19 s, because only about a third of its proposals were right.

llama-server is found with LLAMA_SERVER, on the PATH, or in ~/tools/llama.cpp/<release>/.
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codebridge.tools import tools_dir  # noqa: E402
from codebridge.transform.model_transformer import (Rejected, UnitModel, close_placeholders,  # noqa: E402
                                                    fill_placeholders, placeholder_overrun)

SEP = "\n// ---- Spring Boot 3 ----\n"       # as in train_qwen_kaggle.py
CONTEXT, MAX_PROMPT, MAX_NEW = 2560, 1200, 1280      # tokens of this model


def find_server() -> str:
    exe = "llama-server.exe" if os.name == "nt" else "llama-server"
    found = os.environ.get("LLAMA_SERVER") or shutil.which("llama-server")
    found = found or next((str(p) for p in sorted((tools_dir() / "llama.cpp").rglob(exe), reverse=True)), None)
    if not found:
        raise SystemExit("llama-server not found: set LLAMA_SERVER or unpack a llama.cpp release in ~/tools/llama.cpp")
    return found


def find_gguf(folder: Path) -> Path | None:
    return next(iter(sorted(folder.glob("*.gguf"))), None) if folder.is_dir() else None


class GgufTransformer(UnitModel):
    def __init__(self, folder: Path, threads: int = 4, max_new: int = MAX_NEW, port: int | None = None):
        """With `port`, a server that is already running is used (tests)."""
        self.max_new = min(max_new, MAX_NEW)
        self.repairs = {"placeholder runs closed": 0, "placeholder counts filled": 0}
        self.repaired: set[str] = set()                     # prompts whose plain greedy answer had a wrong count
        self.done: dict[str, str | Rejected] = {}
        self.proc, self.port = None, port
        if port is None:
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                self.port = s.getsockname()[1]
            self.proc = subprocess.Popen(
                [find_server(), "-m", str(find_gguf(Path(folder))), "-c", str(CONTEXT), "-np", "1", "-t", str(threads),
                 "--host", "127.0.0.1", "--port", str(self.port), "--offline", "--no-ui", "--no-slots", "--log-disable"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._wait()

    def _wait(self, seconds: float = 120) -> None:
        end = time.time() + seconds
        while time.time() < end and self.proc.poll() is None:
            try:
                c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                c.request("GET", "/health")
                if c.getresponse().status == 200:
                    return
            except OSError:
                pass
            time.sleep(0.5)
        self.close()
        raise SystemExit("llama-server did not start")

    def peak_memory_mb(self) -> int | None:
        """The most memory the server process has used so far (working set, file-backed weights included)."""
        if self.proc is None:
            return None
        if os.name != "nt":
            line = next((x for x in Path(f"/proc/{self.proc.pid}/status").read_text().splitlines()
                         if x.startswith("VmHWM")), "")
            return int(line.split()[1]) // 1024 if line else None
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):       # PROCESS_MEMORY_COUNTERS
            _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
                (n, ctypes.c_size_t) for n in ("peak", "now", "a", "b", "c", "d", "pagefile", "peak_pagefile")]
        c = Counters(cb=ctypes.sizeof(Counters))
        ok = ctypes.windll.psapi.GetProcessMemoryInfo(wintypes.HANDLE(int(self.proc._handle)), ctypes.byref(c), c.cb)
        return c.peak // 2 ** 20 if ok else None

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(20)

    def _post(self, path: str, body: dict) -> http.client.HTTPResponse:
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=300)
        c.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        r = c.getresponse()
        if r.status != 200:
            raise RuntimeError(f"llama-server answered {r.status}: {r.read()[:300]!r}")
        return r

    def count(self, text: str) -> int:
        return len(json.loads(self._post("/tokenize", {"content": text}).read())["tokens"])

    def _write(self, prompt: str, start: str, room: int) -> tuple[str, str, int]:
        """Greedy continuation of `start`: (text, "eos" | "stopped" | "limit", tokens). Stopped = the VALUES list it
        is writing already has too many placeholders."""
        r = self._post("/completion", {"prompt": prompt + SEP + start, "n_predict": room, "temperature": 0,
                                       "stream": True, "cache_prompt": True})
        text, n = start, 0
        try:
            for raw in r:
                line = raw.decode("utf8").strip()
                if not line.startswith("data: "):
                    continue
                d = json.loads(line[6:])
                new = d.get("content", "")
                text += new
                if d.get("stop"):
                    return text, "eos" if d.get("stop_type") == "eos" else "limit", d.get("tokens_predicted", n)
                n += 1
                if "?" in new and placeholder_overrun(text):
                    return text, "stopped", n
        finally:
            r.close()
        return text, "limit", n

    def translate(self, prompts: list[str]) -> list[str | Rejected]:
        for p in prompts:
            if p not in self.done:
                self.done[p] = self._draft(p)
        return [self.done[p] for p in prompts]

    def _draft(self, p: str) -> str | Rejected:
        if self.count(p + SEP) > MAX_PROMPT:
            return Rejected("unit too long")
        text, status, room = "", "limit", self.max_new
        for _ in range(4):
            text, status, used = self._write(p, text, room)
            room -= used
            if status != "stopped":
                break
            fixed = close_placeholders(text, p)
            if fixed is None or room <= 0:
                status = "limit"
                break
            self.repairs["placeholder runs closed"] += 1
            self.repaired.add(p)
            text = fixed
        if status != "eos":
            return Rejected("draft truncated")
        text, filled = fill_placeholders(text)
        self.repairs["placeholder counts filled"] += filled
        if filled:
            self.repaired.add(p)
        return text
