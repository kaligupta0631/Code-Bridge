"""Golden-master record and replay over HTTP (FR-V5).

Cases come from `golden_master/cases.json` (written by the generator, FR-G11). They are sent in order;
a response matches when its status and body are identical. Headers are not compared (the legacy app
sends text/plain in ISO-8859-1, Spring Boot in UTF-8).
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CASES_FILE = Path("golden_master") / "cases.json"
MAX_MISMATCHES = 25
# The apps run on this machine: never through a proxy of the network (Windows or HTTP_PROXY settings)
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def load_cases(project: str | Path) -> dict | None:
    f = Path(project) / CASES_FILE
    if not f.exists():
        return None
    return json.loads(f.read_text())


def url_of(base_url: str, req: dict, translate=lambda p: p) -> str:
    path = urllib.parse.quote(translate(req["path"]), safe="/")
    query = urllib.parse.urlencode(req.get("query") or {})
    return f"{base_url.rstrip('/')}{path}" + (f"?{query}" if query else "")


def call(base_url: str, req: dict, translate=lambda p: p, timeout: float = 30) -> dict:
    data = b"" if req["method"] in ("POST", "PUT") else None
    r = urllib.request.Request(url_of(base_url, req, translate), data=data, method=req["method"])
    try:
        with DIRECT.open(r, timeout=timeout) as resp:
            return {"status": resp.status, "body": resp.read().decode("utf-8", "replace")}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "body": e.read().decode("utf-8", "replace")}
    except (urllib.error.URLError, OSError) as e:
        return {"status": 0, "body": f"<no response: {e}>"}


def replay(base_url: str, cases: list[dict], translate=lambda p: p) -> list[dict]:
    """Send every case in order; returns one {status, body} per case."""
    return [call(base_url, c["request"], translate) for c in cases]


def same(a: dict, b: dict) -> bool:
    """Status and body equal; for server errors only the status is compared (error pages differ)."""
    if a["status"] != b["status"]:
        return False
    return a["status"] >= 500 or a["body"] == b["body"]


def compare(cases: list[dict], actual: list[dict], reference: list[dict]) -> dict:
    """Match rate of `actual` against `reference`, with the first mismatches for the report."""
    bad = [i for i, (a, r) in enumerate(zip(actual, reference)) if not same(a, r)]
    by_entity: dict[str, list[int]] = {}
    for i, c in enumerate(cases):
        t = by_entity.setdefault(c.get("entity", "?"), [0, 0])
        t[0] += i not in bad
        t[1] += 1
    return {"total": len(cases), "matched": len(cases) - len(bad),
            "rate": round((len(cases) - len(bad)) / len(cases), 4) if cases else 1.0,
            "by_entity": {k: {"matched": v[0], "total": v[1]} for k, v in sorted(by_entity.items())},
            "mismatches": [{"id": cases[i]["id"], "endpoint": cases[i].get("endpoint", ""),
                            "request": cases[i]["request"], "expected": _short(reference[i]),
                            "actual": _short(actual[i])} for i in bad[:MAX_MISMATCHES]]}


def _short(r: dict) -> dict:
    body = r["body"]
    return {"status": r["status"], "body": body if len(body) <= 300 else body[:300] + "..."}
