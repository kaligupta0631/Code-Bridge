"""The team's own model as 8-bit integers on disk (PR3, PR5).

Quantising at start-up does not save memory: the full 32-bit weights are read first and stay in the
peak. So the 8-bit form is made once (training/compact_model.py) and saved as model-int8.pt next to the
checkpoint; later starts build an empty model and read only that file. The linear layers are 8-bit, the
embeddings and norms stay 32-bit. The file is used only while it belongs to the installed checkpoint.

Rounding is not free: on the 300 held-out units the 8-bit model writes 299 like the rules, the 32-bit one
300. The odd one does not parse, so the pipeline uses the rules for that class. (One scale per weight row
and a 32-bit output layer were tried on that unit and did not help.)
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

COMPACT_FILE = "model-int8.pt"
_CHUNK = 1 << 16


def fingerprint(checkpoint: Path) -> str:
    """Size and 64 samples of the weights file: tells two trainings apart without reading 450 MB."""
    size = checkpoint.stat().st_size
    h = hashlib.sha256(str(size).encode())
    with checkpoint.open("rb") as f:
        for i in range(64):
            f.seek(size * i // 64)
            h.update(f.read(_CHUNK))
    return h.hexdigest()


def quantize(model, torch):
    from torch.ao.quantization import quantize_dynamic
    return quantize_dynamic(model, {torch.nn.Linear}, dtype=torch.qint8)


def save_compact(model_dir: Path, torch, model=None) -> Path:
    from transformers import AutoModelForSeq2SeqLM
    model_dir = Path(model_dir)
    model = model or AutoModelForSeq2SeqLM.from_pretrained(model_dir, dtype=torch.float32)
    out = model_dir / COMPACT_FILE
    part = out.with_suffix(".part")
    torch.save({"checkpoint": fingerprint(model_dir / "model.safetensors"),
                "state": quantize(model.eval(), torch).state_dict()}, part)
    os.replace(part, out)
    return out


def load_compact(model_dir: Path, torch):
    """The model from model-int8.pt, or None when there is no such file or it belongs to other weights."""
    model_dir = Path(model_dir)
    path = model_dir / COMPACT_FILE
    if os.environ.get("CODEBRIDGE_MODEL_COMPACT", "1") == "0" or not path.exists():
        return None
    from torch.ao.nn.quantized.dynamic import Linear as QuantizedLinear
    from transformers import AutoConfig, AutoModelForSeq2SeqLM
    saved = torch.load(path, map_location="cpu", weights_only=True, mmap=True)
    if saved["checkpoint"] != fingerprint(model_dir / "model.safetensors"):
        return None
    with torch.device("meta"):                      # layers without memory: every weight comes from the file
        model = AutoModelForSeq2SeqLM.from_config(AutoConfig.from_pretrained(model_dir))
    for parent in list(model.modules()):
        for name, child in list(parent.named_children()):
            if isinstance(child, torch.nn.Linear):
                layer = QuantizedLinear(1, 1, bias_=child.bias is not None, dtype=torch.qint8)
                layer.in_features, layer.out_features = child.in_features, child.out_features
                setattr(parent, name, layer)        # its weights are set from the file, so none are allocated here
    model.load_state_dict(saved["state"], assign=True)
    del saved
    left = [n for n, p in model.named_parameters() if p.is_meta] + [n for n, b in model.named_buffers() if b.is_meta]
    if left:
        raise ValueError(f"{COMPACT_FILE} lacks {left[:3]}")
    return model.eval()
