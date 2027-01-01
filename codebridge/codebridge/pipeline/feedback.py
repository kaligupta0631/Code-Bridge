"""What the planner does with the reviewers' comments (FR-T2). Plain text matching, no language model.

Three things are understood, and every rejected plan gets an answer the reviewer sees at the next gate:
  - `keep <Class>`, `keep <method>` or `keep <Class.method>`: the item stays in the migrated project, together with
    the dead code it needs to compile;
  - a class name anywhere else ("why is DbUtil high risk?"): its risk score is explained;
  - anything else: the answer says that nothing changed and what can be written instead.
Names may differ in case or by a small typo; the answer then says how the name was read.
"""
from __future__ import annotations

import difflib
import re

from ..analysis.analyzers import risk_parts

HOW_TO = ("nothing in the plan changed: the planner is not a language model. Write `keep SomeClass` or "
          "`keep SomeClass.someMethod` to keep code it wants to remove, or a class name to see why it has its risk")
_KEEP = re.compile(r"\bkeep\s+((?:[A-Za-z_][\w.]*)(?:\s*(?:,|\band\b|&)\s*[A-Za-z_][\w.]*)*)", re.I)
_NAME = re.compile(r"[A-Za-z_][\w.]*")


def _match(word: str, names) -> str | None:
    """The project name a written word means: exact, then ignoring case, then a small typo."""
    names = sorted(names)
    if word in names:
        return word
    low = {n.lower(): n for n in names}
    if word.lower() in low:
        return low[word.lower()]
    close = difflib.get_close_matches(word.lower(), low, n=1, cutoff=0.85) if len(word) >= 5 else []
    return low[close[0]] if close else None


def _read_as(word: str, name: str) -> str:
    return name if word.lower() == name.lower() else f"{name} (read from \"{word}\")"


def explain_risk(row: dict) -> str:
    parts = sorted(risk_parts(row), key=lambda p: -p[1])
    why = ", ".join(f"{label} (+{points:.1f})" for label, points in parts if points >= 0.05)
    return (f"{row['class']}: risk {row['risk']:g}, {row['level']} (medium from 6, high from 12), from {why}. The risk "
            "sets the order of the migration and says where to look closely; it does not change the class")


def read_comments(reviews: list, risk: dict, class_names: list, needed=lambda name: []) -> tuple[set, list]:
    """(names to keep, answers). `reviews` are all gate decisions so far; only those on the latest plan are
    answered, but a `keep` stays in force for every later plan. `needed(name)` lists the dead code that must stay
    with a kept item (analyzers.also_needed)."""
    dead = risk["dead_code"]
    methods = {f"{d['class']}.{d['method']}" for d in dead["dead_methods"]}
    short = {}
    for m in methods:
        short.setdefault(m.split(".")[1], []).append(m)
    ranking = {r["class"]: r for r in risk["ranking"]}
    classes = set(class_names)
    removed = {d["class"] for part in dead.values() if isinstance(part, list) for d in part if "class" in d}
    latest = max([r["plan_revision"] for r in reviews], default=0)
    keep, answers = set(), []
    for r in reviews:
        text, said, used = r.get("comment") or "", [], set()
        for listed in _KEEP.finditer(text):
            for word in _NAME.findall(listed[1]):
                if word.lower() == "and":
                    continue
                word = word.rstrip(".")
                name = _match(word, methods | classes)
                found = [name] if name else short.get(_match(word, short) or "", [])
                used.add(word)
                if not found:
                    said.append(f"\"{word}\": no class or removed method has this name, so nothing was kept for it")
                for f in found:
                    if f in methods or f in removed:
                        also = needed(f)
                        keep |= {f, *also}
                        said.append(f"{_read_as(word, f) if '.' in word or f in classes else f}: kept"
                                    + (f", together with {', '.join(also)}, which it needs" if also else ""))
                    else:
                        said.append(f"{_read_as(word, f)}: the plan was not going to remove it")
        if r["approved"] or r["plan_revision"] != latest or not text.strip():
            continue
        for word in dict.fromkeys(w.rstrip(".") for w in _NAME.findall(text)):
            name = _match(word.split(".")[0], ranking) if word not in used else None
            if name and not any(s.startswith(f"{name}: risk") for s in said):
                note = "" if word.split(".")[0].lower() == name.lower() else f" (\"{word}\" was read as {name})"
                said.append(explain_risk(ranking[name]) + note)
        answers.append({"gate": r["gate"], "comment": text, "answers": said or [HOW_TO]})
    return keep, answers
