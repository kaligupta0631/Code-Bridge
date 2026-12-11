"""Dataset diversity: n-gram Jaccard similarity over Java tokens (FR-G13, FR-E5).

A project is reduced to the set of its token 5-grams (comments dropped, n-grams never cross a
file boundary). Two projects are near-copies when the Jaccard index of their sets is high.
The dataset builder rejects a project whose similarity to any earlier project exceeds
SIMILARITY_THRESHOLD and re-seeds it.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

NGRAM = 5
SIMILARITY_THRESHOLD = 0.6

_STRING = r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\''
# strings are matched first so that "jdbc:mysql://host" is not mistaken for a comment
_COMMENT_RE = re.compile(_STRING + r"|//[^\n]*|/\*.*?\*/", re.S)
_TOKEN_RE = re.compile(_STRING + r"|[A-Za-z_$][\w$]*|\d[\w.]*|\S")


def java_tokens(text: str) -> list[str]:
    no_comments = _COMMENT_RE.sub(lambda m: m.group(0) if m.group(0)[0] in "\"'" else " ", text)
    return _TOKEN_RE.findall(no_comments)


def _h(gram: tuple) -> int:
    # stable across runs (Python's hash() of str is salted per process)
    return int.from_bytes(hashlib.blake2b("\x1f".join(gram).encode(), digest_size=8).digest(), "big")


def shingles(project_dir: str | Path, n: int = NGRAM) -> frozenset[int]:
    out = set()
    for p in sorted((Path(project_dir) / "src/main/java").rglob("*.java")):
        toks = java_tokens(p.read_text(encoding="utf8"))
        out.update(_h(tuple(toks[i:i + n])) for i in range(len(toks) - n + 1))
    return frozenset(out)


def jaccard(a: frozenset, b: frozenset) -> float:
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b)


def pairwise(sets: list[frozenset]) -> list[float]:
    return [jaccard(sets[i], sets[j]) for i in range(len(sets)) for j in range(i + 1, len(sets))]
