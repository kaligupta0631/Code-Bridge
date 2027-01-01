"""Train the model on Kaggle with the Kaggle CLI, on the project owner's own account (FR-M2).

One-time setup, done by the account owner: on kaggle.com verify the phone number (needed for GPU
and internet in kernels), then Settings -> API -> Create New Token and save the token in
%USERPROFILE%\\.kaggle\\access_token (or put the legacy kaggle.json in %USERPROFILE%\\.kaggle\\).

  python training/kaggle_run.py all        # all of the below; leave the terminal open (about 1-3 hours)
  python training/kaggle_run.py all --skip-upload   # the same, reusing the dataset already on Kaggle
  python training/kaggle_run.py upload     # train + validation pairs -> PRIVATE dataset <you>/codebridge-pairs
  python training/kaggle_run.py train      # train_codet5_kaggle.py -> PRIVATE GPU kernel <you>/codebridge-train
  python training/kaggle_run.py status
  python training/kaggle_run.py log        # the kernel's log -> workspace/kaggle/output/log.txt (last lines printed)
  python training/kaggle_run.py download   # trained model -> models/codebridge-codet5p-220m

The second model (FR-M4, train_qwen_kaggle.py) uses the same dataset and a kernel of its own, <you>/codebridge-train-qwen:
  python training/kaggle_run.py all --skip-upload --model qwen [--to <folder>]   # -> models/codebridge-qwen05b

The logistics test set is not uploaded: it is scored on the laptop (training/evaluate_model.py).
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "training" / "data"
STAGE = ROOT / "workspace" / "kaggle"
DATASET = "codebridge-pairs"
# model -> (kernel, training script, folder under models/)
MODELS = {"codet5": ("codebridge-train", "train_codet5_kaggle.py", "codebridge-codet5p-220m"),
          "qwen": ("codebridge-train-qwen", "train_qwen_kaggle.py", "codebridge-qwen05b")}
KERNEL, SCRIPT, MODEL_DIR = *MODELS["codet5"][:2], ROOT / "models" / MODELS["codet5"][2]      # main() sets these


def kaggle(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    exe = shutil.which("kaggle", path=str(Path(sys.executable).parent)) or shutil.which("kaggle") or "kaggle"
    p = subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (p.stdout + p.stderr).strip()
    if out:
        print(out)
    if check and p.returncode != 0:
        sys.exit(p.returncode)
    return p


def username() -> str:
    from kaggle.api.kaggle_api_extended import KaggleApi
    api = KaggleApi()
    api.authenticate()
    user = api.get_config_value("username")
    if not user:
        sys.exit("Kaggle did not report a username for this token.")
    return user


def upload(user: str) -> None:
    d = STAGE / "dataset"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    for f in ("train.jsonl", "validation.jsonl", "manifest.json"):
        shutil.copy(DATA / f, d / f)
    (d / "dataset-metadata.json").write_text(json.dumps(
        {"title": "CodeBridge migration pairs", "id": f"{user}/{DATASET}", "licenses": [{"name": "unknown"}]}, indent=2))
    exists = kaggle("datasets", "status", f"{user}/{DATASET}", check=False).returncode == 0
    if exists:
        kaggle("datasets", "version", "-p", str(d), "-m", "new export", "-r", "skip")
    else:
        kaggle("datasets", "create", "-p", str(d), "-r", "skip")      # private unless --public is given


def wait_for_dataset(user: str, minutes: int = 20) -> None:
    """A new dataset version is processed on Kaggle before a kernel can mount it."""
    for _ in range(minutes * 2):
        p = kaggle("datasets", "status", f"{user}/{DATASET}", check=False)
        if "ready" in (p.stdout + p.stderr).lower():
            return
        time.sleep(30)
    sys.exit("the dataset is still not ready on Kaggle; run `train` again in a few minutes")


def wait_for_kernel(user: str, poll: int = 120) -> bool:
    """Poll the kernel until it finishes. True if it completed."""
    while True:
        p = kaggle("kernels", "status", f"{user}/{KERNEL}", check=False)
        text = (p.stdout + p.stderr).lower()
        if p.returncode != 0:      # a network blip: ask again at the next poll
            text = ""
        if "complete" in text:
            return True
        if "error" in text or "cancel" in text:
            print(f"training stopped; see the log at https://www.kaggle.com/code/{user}/{KERNEL}")
            log(user)
            return False
        print(time.strftime("%H:%M:%S"), "still running; next check in", poll, "s", flush=True)
        time.sleep(poll)


def train(user: str) -> None:
    wait_for_dataset(user)
    d = STAGE / "kernel"
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    shutil.copy(ROOT / "training" / SCRIPT, d / SCRIPT)
    (d / "kernel-metadata.json").write_text(json.dumps({
        "id": f"{user}/{KERNEL}", "title": KERNEL, "code_file": SCRIPT, "language": "python",
        "kernel_type": "script", "is_private": "true", "enable_gpu": "true", "enable_tpu": "false",
        "enable_internet": "true", "machine_shape": "NvidiaTeslaT4", "dataset_sources": [f"{user}/{DATASET}"],
        "competition_sources": [], "kernel_sources": [], "model_sources": []}, indent=2))
    kaggle("kernels", "push", "-p", str(d))
    print(f"training started: https://www.kaggle.com/code/{user}/{KERNEL}")


def readable_log(path: Path) -> str:
    """Kaggle writes the kernel log as a JSON list of {stream_name, time, data}; join the data."""
    raw = path.read_text(encoding="utf8", errors="replace")
    try:
        return "".join(e.get("data", "") for e in json.loads(raw))
    except (ValueError, AttributeError):
        return raw


def log(user: str, lines: int = 60) -> None:
    d = STAGE / "output"
    shutil.rmtree(d, ignore_errors=True)
    kaggle("kernels", "output", f"{user}/{KERNEL}", "-p", str(d))
    logs = list(d.glob("*.log"))
    if not logs:
        sys.exit("no log in the kernel output yet")
    text = readable_log(logs[0])
    (d / "log.txt").write_text(text, encoding="utf8")
    print(f"--- last {lines} lines of the kernel log (all of it in {d / 'log.txt'}) ---")
    print("\n".join(text.splitlines()[-lines:]))


def check_target(folder: Path) -> None:
    """download() replaces this folder, so it may only be new, empty or an earlier model."""
    if folder.exists() and not (folder.is_dir() and ((folder / "run.json").exists() or not any(folder.iterdir()))):
        sys.exit(f"{folder} holds something other than a trained model; choose a new folder")


def download(user: str) -> None:
    check_target(MODEL_DIR)
    d = STAGE / "output"
    shutil.rmtree(d, ignore_errors=True)
    kaggle("kernels", "output", f"{user}/{KERNEL}", "-p", str(d))
    found = next((p.parent for p in d.rglob("run.json")), None)
    if found is None:
        sys.exit("no trained model in the kernel output yet")
    shutil.rmtree(MODEL_DIR, ignore_errors=True)
    MODEL_DIR.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(found, MODEL_DIR)
    for log in d.glob("*.log"):
        shutil.copy(log, MODEL_DIR / "kaggle_kernel.log")
    print(f"model saved to {MODEL_DIR}")
    print((MODEL_DIR / "run.json").read_text())
    shutil.rmtree(d, ignore_errors=True)      # a second copy of several hundred MB


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["all", "upload", "train", "status", "log", "download"])
    ap.add_argument("--skip-upload", action="store_true", help="with all: reuse the dataset already on Kaggle")
    ap.add_argument("--model", choices=list(MODELS), default="codet5")
    ap.add_argument("--to", help="where download puts the model (default: models/<name>)")
    a = ap.parse_args()
    global KERNEL, SCRIPT, MODEL_DIR
    KERNEL, SCRIPT, folder = MODELS[a.model]
    MODEL_DIR = Path(a.to).expanduser() if a.to else ROOT / "models" / folder
    if a.step in ("all", "download"):
        check_target(MODEL_DIR)       # before the training, not after it
    user = username()
    if a.step == "all":
        if not a.skip_upload:
            upload(user)
        train(user)
        time.sleep(60)
        if wait_for_kernel(user):
            download(user)
    elif a.step == "upload":
        upload(user)
    elif a.step == "train":
        train(user)
    elif a.step == "status":
        kaggle("kernels", "status", f"{user}/{KERNEL}")
    elif a.step == "log":
        log(user)
    else:
        download(user)


if __name__ == "__main__":
    main()
