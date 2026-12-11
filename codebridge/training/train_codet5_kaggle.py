"""Fine-tune CodeT5+ 220M on CodeBridge pairs. Run on Kaggle (GPU T4 x2 or P100, free).

Kaggle steps:
  1. Upload training/data/train.jsonl and test.jsonl as a Kaggle Dataset.
  2. New notebook -> Settings -> Accelerator: GPU T4 x2, Internet: on.
  3. !pip install -q "transformers>=4.44" datasets accelerate
  4. Paste this file into a cell (or upload it) and run. About 1-3 hours for ~20k pairs.
  5. Download /kaggle/working/codebridge-codet5p-220m and put it in models/ on the laptop.
     The pipeline picks it up automatically (codebridge/transform/model_transformer.py).
"""
import os

from datasets import load_dataset
from transformers import (AutoModelForSeq2SeqLM, AutoTokenizer, DataCollatorForSeq2Seq, Seq2SeqTrainer,
                          Seq2SeqTrainingArguments)

BASE = "Salesforce/codet5p-220m"
DATA = os.environ.get("CB_DATA", "/kaggle/input/codebridge-pairs")
OUT = os.environ.get("CB_OUT", "/kaggle/working/codebridge-codet5p-220m")
MAX_LEN = 1024

tok = AutoTokenizer.from_pretrained(BASE)
model = AutoModelForSeq2SeqLM.from_pretrained(BASE)
ds = load_dataset("json", data_files={"train": f"{DATA}/train.jsonl", "test": f"{DATA}/test.jsonl"})
ds["train"] = ds["train"].shuffle(seed=1)
split = ds["train"].train_test_split(test_size=0.05, seed=1)   # small validation set from training domains


def prep(batch):
    enc = tok(batch["source"], max_length=MAX_LEN, truncation=True)
    enc["labels"] = tok(text_target=batch["target"], max_length=MAX_LEN, truncation=True)["input_ids"]
    return enc


cols = ds["train"].column_names
train = split["train"].map(prep, batched=True, remove_columns=cols)
val = split["test"].map(prep, batched=True, remove_columns=cols)

args = Seq2SeqTrainingArguments(
    output_dir="/kaggle/working/ckpt", per_device_train_batch_size=4, per_device_eval_batch_size=4,
    gradient_accumulation_steps=4, learning_rate=5e-5, num_train_epochs=3, warmup_ratio=0.05,
    fp16=True, eval_strategy="steps", eval_steps=500, save_steps=500, save_total_limit=2,
    logging_steps=50, load_best_model_at_end=True, report_to="none", predict_with_generate=False)
trainer = Seq2SeqTrainer(model=model, args=args, train_dataset=train, eval_dataset=val,
                         data_collator=DataCollatorForSeq2Seq(tok, model=model))
trainer.train()
trainer.save_model(OUT)
tok.save_pretrained(OUT)
print("saved", OUT)

# Held-out domain (logistics): exact match and parse rate are computed on the laptop with
#   python training/evaluate_model.py --model models/codebridge-codet5p-220m --data training/data/test.jsonl
