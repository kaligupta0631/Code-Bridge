"""Golden-master check (FR-V4, FR-V5): record the cases on the legacy app, replay them on the migrated app.

1. Record: run the legacy project (Docker: JDK 8 + Jetty) on the seeded database and send every case.
   For generated projects the recording is also compared with the generator's predicted responses.
   Recordings are cached by the legacy project's content, so pipeline retries do not rebuild it.
2. Replay: run the migrated project (Docker: JDK 17 + Spring Boot) on an identically seeded database,
   send the same cases with legacy URLs mapped to the new ones, and compare with the recording.
   Behaviour-preservation rate = matching responses / cases.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from codebridge.sandbox import replay as rp
from codebridge.sandbox.routes import route_map, translator
from codebridge.sandbox.runner import IMAGE_VERSION, SandboxError, pick_mode, running_app

CACHE_DIR = Path(os.environ.get("CODEBRIDGE_SANDBOX_CACHE", "workspace/sandbox"))


def project_hash(project: str | Path) -> str:
    """Content hash of a project's source files (build output excluded)."""
    h = hashlib.sha256()
    root = Path(project)
    for f in sorted(p for p in root.rglob("*") if p.is_file() and "target" not in p.relative_to(root).parts):
        h.update(f.relative_to(root).as_posix().encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()


def unanswered(responses: list[dict]) -> int:
    """Requests that got no response at all (status 0), such as time-outs on a busy computer."""
    return sum(r["status"] == 0 for r in responses)


def record_legacy(legacy: str | Path, cases: list[dict], mode: str, log=print, cache_dir: Path | None = None) -> dict:
    """Responses of the legacy app to every case: {mode, responses, seconds, cached}. A request without an answer says
    nothing about the app's behaviour, so an incomplete recording is refused and never cached."""
    cache_dir = Path(cache_dir or CACHE_DIR)
    key = f"{Path(legacy).name}-{mode}-v{IMAGE_VERSION}-{project_hash(legacy)[:16]}"
    cached = cache_dir / "recordings" / f"{key}.json"
    if cached.exists():
        rec = json.loads(cached.read_text())
        if len(rec.get("responses", [])) == len(cases) and not unanswered(rec["responses"]):
            log("legacy recording taken from the cache")
            return {**rec, "cached": True}
    t0 = time.time()
    with running_app("legacy", legacy, Path(legacy) / "golden_master", mode, log) as app:
        responses = rp.replay(app.base_url, cases)
        tail = app.log()
    if n := unanswered(responses):
        raise SandboxError(f"the legacy app did not answer {n} of {len(cases)} requests in time", tail)
    rec = {"mode": mode, "responses": responses, "seconds": round(time.time() - t0, 1), "log_tail": tail[-3000:]}
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_text(json.dumps(rec))
    return {**rec, "cached": False}


def golden_check(legacy: str | Path, modern: str | Path, mode: str = "auto", log=print,
                 cache_dir: Path | None = None) -> dict:
    """Run both apps and compare. Never raises for sandbox problems: they are reported in `status`."""
    doc = rp.load_cases(legacy)
    if not doc:
        return {"status": "skipped: no golden-master cases (golden_master/cases.json)"}
    runner = pick_mode(mode)
    if runner is None:
        return {"status": "skipped: neither Docker nor a local JDK with Maven was found"}
    cases, t0 = doc["cases"], time.time()
    routes = route_map(legacy, modern)
    res = {"status": "ran", "runner": runner, "cases": len(cases), "routes": routes}
    expected = [c["expected"] for c in cases]
    try:
        rec = record_legacy(legacy, cases, runner, log, cache_dir)
        legacy_resp, res["reference"] = rec["responses"], "legacy recording"
        res["legacy_seconds"], res["legacy_cached"] = rec.get("seconds"), rec["cached"]
        res["legacy_vs_expected"] = rp.compare(cases, legacy_resp, expected)
    except SandboxError as ex:
        # still measure the migrated app, against the generator's predicted responses
        legacy_resp, res["reference"] = expected, "generator prediction (legacy run failed)"
        res["legacy_error"], res["legacy_log"] = str(ex), ex.log[-3000:]
    try:
        t1 = time.time()
        with running_app("modern", modern, Path(legacy) / "golden_master", runner, log) as app:
            modern_resp = rp.replay(app.base_url, cases, translator(routes))
        res["modern_seconds"] = round(time.time() - t1, 1)
    except SandboxError as ex:
        res.update(status=f"failed: {ex}", modern_log=ex.log[-3000:], seconds=round(time.time() - t0, 1))
        return res
    res["preservation"] = rp.compare(cases, modern_resp, legacy_resp)
    res["rate"] = res["preservation"]["rate"]
    res["seconds"] = round(time.time() - t0, 1)
    return res


def summary(res: dict) -> str:
    """One line for events, Gate 2 and MIGRATION.md."""
    if res.get("status") != "ran":
        return f"golden master {res.get('status', 'not run')}"
    p = res["preservation"]
    line = (f"golden master: {p['matched']}/{p['total']} responses preserved ({p['rate']:.1%}) vs the "
            f"{res['reference']} [{res['runner']}]")
    if "legacy_vs_expected" in res:
        le = res["legacy_vs_expected"]
        line += f"; legacy matched the generator's prediction on {le['matched']}/{le['total']}"
    return line
