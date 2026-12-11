"""Slot for the team's own fine-tuned model (CodeT5+ 220M, see training/).

The pipeline calls `load_model()`. If no trained checkpoint is present, or the
`transformers` package is not installed, it returns None and the rule-based
transformer handles every class. That keeps the demo runnable on any laptop.

A model draft is accepted only if tree-sitter parses it with no syntax errors;
otherwise the class falls back to the rules (the fallback rate is reported).
"""
from __future__ import annotations

from pathlib import Path

from ..analysis.javaparse import _PARSER

DEFAULT_DIR = Path(__file__).resolve().parents[2] / "models" / "codebridge-codet5p-220m"


class CodeT5Transformer:
    def __init__(self, model_dir: Path, max_len: int = 1024):
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer  # heavy import, only if used
        import torch
        torch.set_num_threads(max(1, (torch.get_num_threads() or 2)))
        self.tok = AutoTokenizer.from_pretrained(model_dir)
        self.model = AutoModelForSeq2SeqLM.from_pretrained(model_dir).eval()
        self.max_len = max_len

    def try_transform(self, layer: str, source: str) -> str | None:
        import torch
        prompt = f"migrate {layer}: {source}"
        ids = self.tok(prompt, return_tensors="pt", truncation=True, max_length=self.max_len).input_ids
        with torch.no_grad():
            out = self.model.generate(ids, max_length=self.max_len, num_beams=4)
        draft = self.tok.decode(out[0], skip_special_tokens=True)
        tree = _PARSER.parse(draft.encode())
        if tree.root_node.has_error:
            return None
        return draft


def load_model(model_dir: str | Path | None = None):
    d = Path(model_dir) if model_dir else DEFAULT_DIR
    if not (d / "config.json").exists():
        return None
    try:
        return CodeT5Transformer(d)
    except Exception:  # transformers/torch missing or a bad checkpoint: fall back to rules
        return None
