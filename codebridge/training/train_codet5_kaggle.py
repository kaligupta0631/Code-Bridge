"""Fine-tune CodeT5+ 220M on CodeBridge member-level pairs (FR-M2). Runs on a free Kaggle GPU (T4).

training/kaggle_run.py uploads training/data as a private Kaggle dataset and pushes this file as a
private script kernel (GPU, internet on for pip and the base model). By hand: upload the three .jsonl
files as a dataset, make a notebook with GPU T4 and internet on, add the dataset, paste this file in a
cell and run it.

Writes to /kaggle/working:
  codebridge-codet5p-220m/   the model (fp16 safetensors) + tokenizer + train_log.json + run.json
The laptop loads it from models/codebridge-codet5p-220m (codebridge/transform/model_transformer.py).

Train: banking, insurance, telecom. Model selection: eval loss on healthcare (validation). The
logistics test set is not touched here; training/evaluate_model.py scores it on the laptop.
"""
import glob
import json
import os
import random
import shutil
import subprocess
import sys
import time

if os.path.exists("/kaggle"):
    import socket
    try:
        socket.getaddrinfo("pypi.org", 443)
        socket.getaddrinfo("huggingface.co", 443)
    except OSError:
        sys.exit("This kernel has no internet, so it cannot install transformers or download the base model. "
                 "On kaggle.com, verify your phone number (Settings -> Phone verification; it also unlocks GPUs), "
                 "then run `python training/kaggle_run.py all` again.")
    # One T4: torch's DataParallel over Kaggle's two T4s gathers outputs on the first GPU and ran out of memory.
    os.environ.setdefault("CUDA_VISIBLE_DEVICES", "0")
    # pin the version the laptop runs, so the saved model loads there
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "transformers==4.57.6", "accelerate>=1.0"],
                   check=True)

import torch  # noqa: E402
from transformers import (AutoModelForSeq2SeqLM, AutoTokenizer, DataCollatorForSeq2Seq, Seq2SeqTrainer,  # noqa: E402
                          Seq2SeqTrainingArguments)

BASE = "Salesforce/codet5p-220m"
DATA = os.environ.get("CB_DATA") or os.path.dirname(
    (glob.glob("/kaggle/input/**/train.jsonl", recursive=True) or ["training/data/train.jsonl"])[0])
WORK = os.environ.get("CB_WORK", "/kaggle/working")
OUT = os.path.join(WORK, "codebridge-codet5p-220m")
MAX_SOURCE, MAX_TARGET = 768, 896          # same limits as the export and the laptop's decoder
EPOCHS = float(os.environ.get("CB_EPOCHS", "3"))
VAL_PAIRS = int(os.environ.get("CB_VAL_PAIRS", "800"))
SMOKE = os.environ.get("CB_SMOKE") == "1"   # a few steps on CPU, to test this script

t0 = time.time()
print("data:", DATA, "cuda:", torch.cuda.is_available(), "gpus:", torch.cuda.device_count(), flush=True)


def load(name):
    with open(os.path.join(DATA, f"{name}.jsonl"), encoding="utf8") as f:
        return [json.loads(line) for line in f]


train_rows, val_rows = load("train"), load("validation")
random.Random(1).shuffle(val_rows)
val_rows = val_rows[:VAL_PAIRS]
if SMOKE:
    train_rows, val_rows = train_rows[:16], val_rows[:4]
print(f"train {len(train_rows)} pairs, validation {len(val_rows)} pairs", flush=True)

tok = AutoTokenizer.from_pretrained(BASE)
model = AutoModelForSeq2SeqLM.from_pretrained(BASE)


def dataset(rows):
    enc = tok([r["source"] for r in rows], max_length=MAX_SOURCE, truncation=True)
    labels = tok(text_target=[r["target"] for r in rows], max_length=MAX_TARGET, truncation=True)["input_ids"]
    return [{"input_ids": i, "attention_mask": a, "labels": y}
            for i, a, y in zip(enc["input_ids"], enc["attention_mask"], labels)]


train, val = dataset(train_rows), dataset(val_rows)
gpu = torch.cuda.is_available()
args = Seq2SeqTrainingArguments(
    output_dir=os.path.join(WORK, "ckpt"), per_device_train_batch_size=4, per_device_eval_batch_size=8,
    gradient_accumulation_steps=4, learning_rate=5e-5, weight_decay=0.01, num_train_epochs=EPOCHS,
    warmup_ratio=0.05, lr_scheduler_type="linear", fp16=gpu, group_by_length=True,
    gradient_checkpointing=True,        # the longest batches (768 in, 896 out) need 14 GB of activations without it
    prediction_loss_only=True,          # eval_loss only: keeping 800 x 896 x 32k logits would not fit
    eval_strategy="steps", eval_steps=2 if SMOKE else 250, save_steps=2 if SMOKE else 250, save_total_limit=2,
    logging_steps=1 if SMOKE else 25, load_best_model_at_end=True, metric_for_best_model="eval_loss",
    greater_is_better=False, max_steps=4 if SMOKE else -1, report_to="none", predict_with_generate=False,
    dataloader_num_workers=2 if gpu else 0, seed=1)
trainer = Seq2SeqTrainer(model=model, args=args, train_dataset=train, eval_dataset=val,
                         data_collator=DataCollatorForSeq2Seq(tok, model=model))
trainer.train()
final_eval = trainer.evaluate()

# Quick check on validation units: greedy, the decoding the laptop uses.
best = trainer.model.eval()
dev = next(best.parameters()).device
sample = val_rows[: (2 if SMOKE else 100)]
exact = 0
with torch.no_grad():
    for r in sample:
        ids = tok(r["source"], return_tensors="pt", max_length=MAX_SOURCE, truncation=True).input_ids.to(dev)
        out = best.generate(ids, max_new_tokens=MAX_TARGET, num_beams=1, do_sample=False)
        exact += tok.decode(out[0], skip_special_tokens=True).strip() == r["target"].strip()

shutil.rmtree(OUT, ignore_errors=True)
best.half().save_pretrained(OUT, safe_serialization=True)
tok.save_pretrained(OUT)
with open(os.path.join(OUT, "train_log.json"), "w") as f:
    json.dump(trainer.state.log_history, f, indent=1)
run = {"base": BASE, "train_pairs": len(train_rows), "validation_pairs": len(val_rows), "epochs": EPOCHS,
       "max_source": MAX_SOURCE, "max_target": MAX_TARGET, "best_checkpoint": trainer.state.best_model_checkpoint,
       "final_eval": final_eval, "validation_exact_match_greedy": exact / max(len(sample), 1),
       "validation_sample": len(sample), "gpus": torch.cuda.device_count(),
       "gpu_name": torch.cuda.get_device_name(0) if gpu else "cpu", "minutes": round((time.time() - t0) / 60, 1),
       "torch": torch.__version__, "transformers": __import__("transformers").__version__}
manifest = os.path.join(DATA, "manifest.json")
if os.path.exists(manifest):
    with open(manifest) as f:
        m = json.load(f)
    run["data"] = {k: m.get(k) for k in ("generator_version", "seeds", "verified_with_mvn_test", "split")}
with open(os.path.join(OUT, "run.json"), "w") as f:
    json.dump(run, f, indent=1)
shutil.rmtree(os.path.join(WORK, "ckpt"), ignore_errors=True)   # optimizer states: GBs we do not need
print(json.dumps(run, indent=1), flush=True)
