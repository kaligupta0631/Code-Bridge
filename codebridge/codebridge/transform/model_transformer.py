"""Slot for the team's own fine-tuned model (CodeT5+ 220M, see training/). No hosted LLM is used.

The pipeline calls `load_model()`. If no trained checkpoint is in models/, or torch/transformers are
not installed, it returns None and the rule-based transformer handles every class, so the demo runs
on any laptop.

With a model, each web, service and DAO class is migrated unit by unit (members.py: the header and
each method that uses a legacy API) and put back together. A draft is used only if:
  1. every unit fits the model (at most MAX_SOURCE tokens) and ends before MAX_NEW tokens,
  2. the assembled class parses with tree-sitter and declares a class,
  3. the project compiles (compile_check(), when Maven with JDK 17+ is installed).
Otherwise the rules' version of that class is used. The fallback rate is reported (FR-D2).

Decoding is greedy with copy look-ahead: most of a migrated unit is copied from its input (or repeats
what it already wrote, such as imports), so the decoder proposes the tokens that follow the n-gram it
just wrote and the model checks them all in one forward pass. The output is the same as plain greedy
decoding, about 3 to 9 times faster on these units.

One constraint is enforced while decoding: an SQL `INSERT INTO t (c1, ..., cn) VALUES (?, ...)` has as
many `?` as the columns the model has just written. Copying a long run of identical `?, ` tokens is the
model's one weak spot (it miscounted or never stopped on about 6% of held-out units): when a run passes
n, the decoder closes it with exactly n, copies the rest of that line from the source (`)");`) and
lets the model go on from there; a finished draft with too few is filled up. The compile check cannot see a wrong count (it is inside a string), so this also
keeps a runtime SQL error out of the drafts. `repairs` counts both.
"""
from __future__ import annotations

import difflib
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from ..analysis.javaparse import _PARSER
from ..sandbox.runner import maven
from .compact_model import load_compact
from .members import assemble, class_name, units

DEFAULT_DIR = Path(__file__).resolve().parents[2] / "models" / "codebridge-codet5p-220m"
MAX_SOURCE = 768      # tokens; the longest unit in the generated projects is about 700
MAX_NEW = 896         # a migrated unit can be a little longer than its input
LOOKAHEAD = 24        # at most this many proposed tokens checked per step (adaptive, from 8, at least 4)
LOOKAHEAD_START, LOOKAHEAD_MIN = 8, 4
NGRAM = 3             # how many of the last written tokens are matched against the input


@dataclass
class Rejected:
    reason: str


# An INSERT whose VALUES list holds only `?` placeholders; group 1 = columns, group 2 = the placeholders.
OPEN_VALUES = re.compile(r"INSERT\s+INTO\s+\w+\s*\(([^()]*)\)\s*VALUES\s*\(([?\s,]*)")
FULL_VALUES = re.compile(r"(INSERT\s+INTO\s+\w+\s*\(([^()]*)\)\s*VALUES\s*\()([?\s,]*\?)(\s*\))")


def _columns(cols: str) -> int:
    return len([c for c in cols.split(",") if c.strip()])


def _open_run(text: str) -> re.Match | None:
    """The VALUES list the text ends inside, if any."""
    last = None
    for m in OPEN_VALUES.finditer(text):
        last = m
    return last if last is not None and last.end() == len(text) else None


def placeholder_overrun(text: str) -> bool:
    """The text ends inside a VALUES list that already has more `?` than its INSERT has columns."""
    m = _open_run(text)
    return m is not None and m.group(2).count("?") > _columns(m.group(1))


def _line_end(source: str, table: str) -> str:
    """What follows the VALUES list of the same INSERT in the unit's source, to the end of that line
    (usually `)");`), so the model goes on after the statement rather than guessing how it ends."""
    for line in source.splitlines():
        m = re.search(r"INSERT\s+INTO\s+" + re.escape(table) + r"\s*\([^()]*\)\s*VALUES\s*\([?\s,]*(\).*)$", line)
        if m:
            return m.group(1).rstrip()
    return ")"


def close_placeholders(text: str, source: str = "") -> str | None:
    """The text with the VALUES list it ends inside cut to one `?` per column and closed the way the
    source closes the same statement."""
    m = _open_run(text)
    if m is None or not _columns(m.group(1)):
        return None
    table = re.match(r"INSERT\s+INTO\s+(\w+)", m.group(0)).group(1)
    return text[:m.start(2)] + ", ".join(["?"] * _columns(m.group(1))) + _line_end(source, table)


def fill_placeholders(text: str) -> tuple[str, int]:
    """Give every complete `VALUES (?, ...)` one `?` per column. Returns the text and how many changed."""
    changed = 0

    def fix(m):
        nonlocal changed
        n = _columns(m.group(2))
        if not n or m.group(3).count("?") == n:
            return m.group(0)
        changed += 1
        return m.group(1) + ", ".join(["?"] * n) + m.group(4)

    return FULL_VALUES.sub(fix, text), changed


class UnitModel:
    """Migrates units; subclasses implement translate(). migrate_class() is shared."""

    def translate(self, prompts: list[str]) -> list[str | Rejected]:
        raise NotImplementedError

    def migrate_class(self, layer: str, text: str, path: str | None = None,
                      strict: bool = True) -> tuple[str | None, dict]:
        """The class from its units' drafts. strict=False is the "model only" baseline (FR-E2): no draft is
        rejected; a unit the model cannot draft keeps its legacy source, and a draft that does not parse is
        still returned (info["reason"] says what a strict run would have rejected)."""
        t0 = time.perf_counter()
        u = units(layer, text, path)
        if u is None:
            return (None if strict else text), {"reason": "class cannot be split", "units": 0, "seconds": 0.0}
        sp, us = u
        outs = self.translate([x.prompt for x in us])
        info = {"units": len(us), "seconds": round(time.perf_counter() - t0, 2)}
        bad = next((o for o in outs if isinstance(o, Rejected)), None)
        if bad:
            info["reason"] = bad.reason
            if strict:
                return None, info
            outs = [x.source if isinstance(o, Rejected) else o for x, o in zip(us, outs)]
        methods = list(sp.methods)
        for x, o in zip(us[1:], outs[1:]):
            methods[x.index] = o
        try:
            draft = assemble(outs[0], methods)
        except ValueError:
            info["reason"] = "header incomplete"
            return (None if strict else text), info
        if _PARSER.parse(draft.encode()).root_node.has_error:
            info["reason"] = info.get("reason", "does not parse")
            return (None if strict else draft), info
        if not class_name(draft):
            info["reason"] = "no class declaration"
            return (None if strict else text), info
        return draft, info


class CodeT5Transformer(UnitModel):
    def __init__(self, model_dir: Path, threads: int | None = None, max_new: int = MAX_NEW):
        import torch  # heavy imports, only when a model is installed
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer
        self.torch = torch
        self.tok = AutoTokenizer.from_pretrained(model_dir)
        self.model = load_compact(model_dir, torch)
        self.compact = self.model is not None
        # each decoding step is small: 8-bit layers are fastest on one core, 32-bit layers on four (measured
        # on the reference laptop, i5-1235U; more threads wait for each other on its slower cores)
        torch.set_num_threads(threads or int(os.environ.get("CODEBRIDGE_MODEL_THREADS", "1" if self.compact else "4")))
        if self.model is None:
            self.model = AutoModelForSeq2SeqLM.from_pretrained(model_dir, dtype=torch.float32).eval()
        self.start = self.model.config.decoder_start_token_id
        self.eos = self.model.config.eos_token_id
        self.max_new = max_new
        self.repairs = {"placeholder runs closed": 0, "placeholder counts filled": 0}
        self.done: dict[str, str | Rejected] = {}      # decoding is deterministic: a repeated unit is drafted once

    def _text(self, tokens: list[int]) -> str:
        return self.tok.decode(tokens, skip_special_tokens=True)

    def _overrun(self, tokens: list[int], new: list[int]) -> bool:
        return "?" in self._text(new) and placeholder_overrun(self._text(tokens))

    def translate(self, prompts: list[str]) -> list[str | Rejected]:
        for p in prompts:
            if p not in self.done:
                self.done[p] = self._draft(p)
        return [self.done[p] for p in prompts]

    def _draft(self, p: str) -> str | Rejected:
        ids = self.tok(p).input_ids
        if len(ids) > MAX_SOURCE:
            return Rejected("unit too long")
        prefix: list[int] = []
        for _ in range(4):          # a unit has at most a few INSERTs
            gen, status = decode(self.model, ids, self.start, self.eos, self.max_new, self.torch,
                                 prefix=prefix, stop=self._overrun)
            if status != "stopped":
                break
            fixed = close_placeholders(self._text(gen), p)
            if fixed is None:
                status = "limit"
                break
            self.repairs["placeholder runs closed"] += 1
            prefix = self.tok(fixed, add_special_tokens=False).input_ids
        if status != "eos":
            return Rejected("draft truncated")
        text, filled = fill_placeholders(self._text(gen))
        self.repairs["placeholder counts filled"] += filled
        return text


def _propose(src: list[int], dec: list[int], k: int, n: int, at: int = 0) -> tuple[list[int], int, bool]:
    """Up to k tokens to check next: what follows dec's last n (or fewer) tokens in the input, searching
    from where the previous copy ended (`at`, so repeated lines such as `}` do not send it elsewhere);
    failing that, what followed the same 2+ tokens earlier in dec itself (repeated imports, annotations).
    Returns the proposal, the input position after it (for `at`) and whether it came from the input."""
    for size in range(min(n, len(dec)), 0, -1):
        tail = dec[-size:]
        last = len(src) - size - 1
        begin = min(max(at - size, 0), last + 1)
        for i in [*range(begin, last + 1), *range(0, begin)]:
            if src[i:i + size] == tail:
                return src[i + size:i + size + k], i + size, True
        if size >= 2:
            for j in range(len(dec) - size - 1, -1, -1):
                if dec[j:j + size] == tail:
                    return dec[j + size:j + size + k], at, False
    return [], at, False


def copy_decode(model, src: list[int], start: int, eos: int, max_new: int, torch, k: int = LOOKAHEAD,
                n: int = NGRAM, partial: bool = False) -> list[int] | None:
    """Greedy decoding with copy look-ahead (see decode). Returns the tokens before EOS; None if there is
    no EOS by max_new (or, with partial=True, the tokens so far)."""
    tokens, status = decode(model, src, start, eos, max_new, torch, k=k, n=n)
    return tokens if status == "eos" or partial else None


def decode(model, src: list[int], start: int, eos: int, max_new: int, torch, k: int = LOOKAHEAD,
           n: int = NGRAM, prefix: list[int] | tuple = (), stop=None) -> tuple[list[int], str]:
    """Greedy decoding that checks proposed tokens (see _propose) in one forward pass each. The look-ahead
    grows while proposals are accepted and shrinks when they are not (between 4 and k tokens). `prefix`
    is forced as the start of the output; `stop(tokens, new)` may end decoding early after a step.
    Returns (tokens without start or EOS, "eos" | "stopped" | "limit")."""
    lo = min(LOOKAHEAD_MIN, k)
    width = min(LOOKAHEAD_START, k)
    with torch.inference_mode():
        enc = model.get_encoder()(input_ids=torch.tensor([src]))
        dec, past, at = [start, *prefix], None, 0
        while len(dec) <= max_new:
            cand, pos, from_src = _propose(src, dec, width, n, at) if len(dec) > n else ([], at, False)
            feed = (dec[-1:] if past is not None else dec) + cand
            out = model(encoder_outputs=enc, decoder_input_ids=torch.tensor([feed]), past_key_values=past,
                        use_cache=True)
            pred = out.logits[0, -(len(cand) + 1):].argmax(-1).tolist()
            ok = 0
            while ok < len(cand) and pred[ok] == cand[ok]:
                ok += 1
            new = cand[:ok] + [pred[ok]]
            if from_src:
                at = pos + ok
            if cand:
                width = min(width + 8, k) if ok == len(cand) else max(lo, ok + 2)
            past = out.past_key_values
            past.crop(len(dec) + ok)
            dec += new
            if eos in new:
                return dec[1:dec.index(eos)], "eos"
            if stop is not None and stop(dec[1:], new):
                return dec[1:], "stopped"
        return dec[1:max_new + 1], "limit"


def model_dir() -> Path:
    return Path(os.environ.get("CODEBRIDGE_MODEL", DEFAULT_DIR))


def model_installed() -> bool:
    return (model_dir() / "config.json").exists()


_LOADED: dict = {}


def load_model(path: str | Path | None = None):
    """The installed model (loaded once per process and checkpoint), or None."""
    d = Path(path) if path else model_dir()
    cfg = d / "config.json"
    if not cfg.exists():
        return None
    key = (str(d.resolve()), cfg.stat().st_mtime)
    if key not in _LOADED:
        try:
            _LOADED.clear()
            _LOADED[key] = CodeT5Transformer(d)
        except Exception:  # torch/transformers missing or a bad checkpoint: fall back to rules
            return None
    return _LOADED[key]


def unload_model() -> None:
    """Free the model (about 1.6 GB with torch) before Maven and the sandbox start their JVMs: on an
    8 GB laptop both at once swap. The next job loads it again (about 10 s)."""
    import gc
    _LOADED.clear()
    gc.collect()


ERROR_FILE = re.compile(r"(?:\[ERROR\]\s+)?(\S+?\.java):\[\d+,\d+\]")


def _error_files(out_dir: Path, text: str) -> set[str]:
    """Project-relative paths of the .java files Maven reported errors in."""
    root = out_dir.resolve().as_posix().lower()
    found = set()
    for m in ERROR_FILE.finditer(text):
        p = m.group(1).replace("\\", "/").lstrip("/")
        low = p.lower()
        i = low.find(root.lstrip("/"))
        if i >= 0:
            found.add(p[i + len(root.lstrip("/")):].lstrip("/"))
        elif "src/main/java/" in p:
            found.add("src/main/java/" + p.split("src/main/java/", 1)[1])
    return found


def compile_check(out_dir: str | Path, legacy_dir: str | Path, res: dict, mvn: str, rounds: int = 3,
                  timeout: int = 900) -> dict:
    """Compile the migrated project; put the rules' version back for every model-drafted class that
    does not compile (all of them if the errors are elsewhere), then compile again."""
    out_dir, legacy_dir = Path(out_dir), Path(legacy_dir)
    pending = dict(res.get("fallbacks", {}))
    reverted = []
    for n in range(1, rounds + 1):
        if not pending:
            break
        p = maven(out_dir, "compile", timeout=timeout, mvn=mvn)
        if p.returncode == 0:
            return {"status": "passed", "rounds": n, "reverted": reverted}
        errs = _error_files(out_dir, p.stdout + p.stderr)
        bad = [rel for rel in pending if rel in errs] or list(pending)
        for rel in bad:
            _revert(out_dir, legacy_dir, res, rel, pending.pop(rel))
            reverted.append(rel)
    return {"status": "rules only" if not pending else "failed", "rounds": rounds, "reverted": reverted}


def _revert(out_dir: Path, legacy_dir: Path, res: dict, rel: str, fb: dict) -> None:
    (out_dir / rel).unlink(missing_ok=True)
    (out_dir / fb["rule_rel"]).write_text(fb["text"])
    res["file_map"][fb["legacy"]] = fb["rule_rel"]
    src = (legacy_dir / fb["legacy"]).read_text()
    res["diffs"] = [d for d in res["diffs"] if d["modern"] != rel]
    res["diffs"].append({"legacy": fb["legacy"], "modern": fb["rule_rel"], "diff": "".join(difflib.unified_diff(
        src.splitlines(True), fb["text"].splitlines(True), fromfile=f"legacy/{fb['legacy']}",
        tofile=f"modern/{fb['rule_rel']}"))})
    cls = Path(fb["legacy"]).stem
    res["log"] = [l for l in res["log"] if not l.startswith(f"{cls}: drafted by the model")]
    res["log"] += [f"{cls}: model draft did not compile, rules used"] + fb["log"]
    st = res["model"]
    st["model_used"] -= 1
    st["fallback"] += 1
    st["reasons"]["does not compile"] = st["reasons"].get("does not compile", 0) + 1
