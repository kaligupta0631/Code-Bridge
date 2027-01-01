"""Make model-int8.pt, the 8-bit form of the trained model that the app loads (PR3, PR5).

    python training/compact_model.py [--model models/codebridge-codet5p-220m]

Run it once after `kaggle_run.py download`. It needs about 2.5 GB of free memory for a few seconds; the app
then needs much less. CODEBRIDGE_MODEL_COMPACT=0 makes the app use the 32-bit weights again.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codebridge.transform.compact_model import save_compact  # noqa: E402
from codebridge.transform.model_transformer import model_dir  # noqa: E402

if __name__ == "__main__":
    import torch
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default=str(model_dir()))
    out = save_compact(Path(ap.parse_args().model), torch)
    print(f"{out}: {out.stat().st_size / 1e6:.0f} MB")
