"""Second model (FR-M4): LoRA on Qwen2.5-Coder 0.5B, merged and stored as a 4-bit GGUF file for llama.cpp.

Trained on the same pairs as CodeT5+ (train_codet5_kaggle.py), so the two can be compared. Runs on a free
Kaggle GPU (T4); training/kaggle_run.py --model qwen pushes this file as a private script kernel. The base
model (Apache 2.0) is fetched by Kaggle, not by the laptop. No hosted model is called anywhere.

Writes to /kaggle/working/codebridge-qwen05b/:
  model-q4_k_m.gguf     the merged model, 4-bit (the laptop runs it with training/gguf_model.py)
  lora.safetensors      the trained LoRA matrices
  run.json, train_log.json

Train: banking, insurance, telecom. Model selection: loss on healthcare (validation). The logistics test set
is not touched here. Before training, a preflight converts the untrained base model and runs the largest batch,
so a wrong tool version or too little GPU memory shows up in minutes, not after the training.
"""
import glob
import hashlib
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tarfile
import time
import traceback
import urllib.request

KAGGLE = os.path.exists("/kaggle")
if KAGGLE:
    os.environ.setdefault("CUDA_VISIBLE_DEVICES", "0")
    os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    # the version llama.cpp's converter asks for, and the one the first model was trained with
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "transformers==4.57.6", "sentencepiece"], check=True)

import torch  # noqa: E402
from torch import nn  # noqa: E402
from torch.nn import functional as F  # noqa: E402
from torch.utils.checkpoint import checkpoint  # noqa: E402

BASE = os.environ.get("CB_BASE", "Qwen/Qwen2.5-Coder-0.5B")
REVISION = "8123ea2e9354afb7ffcc6c8641d1b2f5ecf18301"
LLAMA = "b13880"      # llama.cpp release: the laptop uses the same one
LLAMA_BIN = f"llama-{LLAMA}-bin-ubuntu-x64.tar.gz"
LLAMA_SHA256 = "968a0f3ce8e134d4495c13cbe3eedbbbd3f41e5955024181b2bdbf8d9d5cb2f6"
WORK = os.environ.get("CB_WORK", "/kaggle/working")
TMP = os.environ.get("CB_TMP", "/tmp/cb")
OUT = os.path.join(WORK, "codebridge-qwen05b")
SEP = "\n// ---- Spring Boot 3 ----\n"       # between the prompt and the answer; gguf_model.py uses the same
RANK, ALPHA, LR = 16, 32, 2e-4
TARGETS = ("q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj")
EPOCHS = float(os.environ.get("CB_EPOCHS", "3"))
MAX_MINUTES = float(os.environ.get("CB_MAX_MINUTES", "300"))     # training stops here and keeps the best state
STEP_TOKENS = 12000                                              # per optimizer step: about 20 pairs
EVAL_EVERY = int(os.environ.get("CB_EVAL_EVERY", "200"))
T0 = time.time()


def say(*a):
    print(f"[{(time.time() - T0) / 60:6.1f} min]", *a, flush=True)


# ---- LoRA -----------------------------------------------------------------------------------------------------
class LoRA(nn.Module):
    """A frozen linear layer plus a trained low-rank change: W x + (alpha / r) B A x."""

    def __init__(self, base: nn.Linear, r: int = RANK, alpha: int = ALPHA):
        super().__init__()
        self.base, self.scale = base, alpha / r
        dev = base.weight.device
        self.A = nn.Parameter(torch.empty(r, base.in_features, device=dev, dtype=torch.float32))
        self.B = nn.Parameter(torch.zeros(base.out_features, r, device=dev, dtype=torch.float32))
        nn.init.kaiming_uniform_(self.A, a=math.sqrt(5))

    def forward(self, x):
        y = self.base(x)
        # autocast brings x and the matrices to 16 bit; a 32-bit copy of x per layer would double the memory
        return y + (F.linear(F.linear(x, self.A), self.B) * self.scale).to(y.dtype)

    def merged(self) -> nn.Linear:
        w = self.base.weight
        w.data = (w.data.float() + self.B.data @ self.A.data * self.scale).to(w.dtype)
        return self.base


def add_lora(model) -> list:
    for p in model.parameters():
        p.requires_grad_(False)
    for parent in list(model.modules()):
        for name, child in list(parent.named_children()):
            if name in TARGETS and isinstance(child, nn.Linear):
                setattr(parent, name, LoRA(child))
    return [p for p in model.parameters() if p.requires_grad]


def merge_lora(model) -> None:
    for parent in list(model.modules()):
        for name, child in list(parent.named_children()):
            if isinstance(child, LoRA):
                setattr(parent, name, child.merged())


def lora_state(model) -> dict:
    return {n: p.detach().cpu().clone() for n, p in model.named_parameters() if p.requires_grad}


def load_state(model, state: dict) -> None:
    for n, p in model.named_parameters():
        if p.requires_grad:
            p.data.copy_(state[n].to(p.device))


# ---- data -----------------------------------------------------------------------------------------------------
def encode(tok, rows: list) -> list:
    """[(prompt ids, answer ids + end)]; the loss counts the answer only."""
    def ids(texts):
        return tok(texts, add_special_tokens=False)["input_ids"]
    return [(p, t + [tok.eos_token_id])
            for p, t in zip(ids([r["source"] + SEP for r in rows]), ids([r["target"] for r in rows]))]


def batches(items: list, budget: int, rng=None) -> list:
    """Groups of similar length with at most `budget` tokens including padding."""
    order = list(range(len(items)))
    size = [len(p) + len(t) for p, t in items]
    if rng:
        rng.shuffle(order)
        order = [i for k in range(0, len(order), 1024) for i in sorted(order[k:k + 1024], key=size.__getitem__)]
    else:
        order.sort(key=size.__getitem__)
    out, cur, longest = [], [], 0
    for i in order:
        longest_now = max(longest, size[i])
        if cur and longest_now * (len(cur) + 1) > budget:
            out.append(cur)
            cur, longest_now = [], size[i]
        cur.append(i)
        longest = longest_now
    out.append(cur)
    if rng:
        rng.shuffle(out)
    return out


def collate(items: list, pad: int, dev):
    n = max(len(p) + len(t) for p, t in items)
    ids = torch.full((len(items), n), pad)
    labels = torch.full((len(items), n), -100)
    mask = torch.zeros((len(items), n), dtype=torch.long)
    for k, (p, t) in enumerate(items):
        m = len(p) + len(t)
        ids[k, :m] = torch.tensor(p + t)
        labels[k, len(p):m] = torch.tensor(t)
        mask[k, :m] = 1
    return ids.to(dev), mask.to(dev), labels.to(dev)


def answer_loss(model, batch):
    """(summed loss, number of answer tokens). Only the answer's positions go through the large output layer
    (151,936 scores per token), 512 at a time, and each piece is computed again for its gradient instead of kept."""
    ids, mask, labels = batch
    h = model.model(input_ids=ids, attention_mask=mask, use_cache=False).last_hidden_state[:, :-1]
    want = labels[:, 1:]
    at = want != -100
    h, want = h[at], want[at]

    def part(x, y):
        return F.cross_entropy(model.lm_head(x).float(), y, reduction="sum")
    total = sum(checkpoint(part, x, y, use_reentrant=False) for x, y in zip(h.split(512), want.split(512)))
    return total, len(want)


def backward(model, params, scaler, items, pad, dev, amp, count) -> tuple:
    """Adds the gradient of these pairs. A batch that does not fit the GPU is split in two; what the failed
    attempt had already added is taken back first. Returns (summed loss, number of splits)."""
    saved = [None if p.grad is None else p.grad.clone() for p in params]
    loss = None
    try:
        with torch.autocast(dev.type, dtype=torch.float16, enabled=amp):
            loss, _ = answer_loss(model, collate(items, pad, dev))
        scaler.scale(loss / count).backward()
        return loss.item(), 0
    except torch.cuda.OutOfMemoryError:
        if len(items) == 1:
            raise
    loss = None
    for p, g in zip(params, saved):
        p.grad = g
    if dev.type == "cuda":
        torch.cuda.empty_cache()
    half = len(items) // 2
    a, n = backward(model, params, scaler, items[:half], pad, dev, amp, count)
    b, m = backward(model, params, scaler, items[half:], pad, dev, amp, count)
    return a + b, n + m + 1


# ---- llama.cpp ------------------------------------------------------------------------------------------------
def run(cmd: list, **kw) -> subprocess.CompletedProcess:
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, errors="replace",
                       stdin=subprocess.DEVNULL, **kw)
    if p.returncode:
        raise RuntimeError(f"{os.path.basename(str(cmd[0]))} {os.path.basename(str(cmd[1]))} failed "
                           f"({p.returncode}):\n{(p.stdout + p.stderr)[-3000:]}")
    return p


def find(root: str, name: str) -> str:
    return next(iter(glob.glob(os.path.join(root, "**", name), recursive=True)), "")


def get_llama() -> dict:
    """llama.cpp's converter (source) and its quantizer (release build, or compiled here if that does not start)."""
    url = "https://github.com/ggml-org/llama.cpp"
    os.makedirs(TMP, exist_ok=True)
    src, binary = os.path.join(TMP, "src.tar.gz"), os.path.join(TMP, LLAMA_BIN)
    urllib.request.urlretrieve(f"{url}/archive/refs/tags/{LLAMA}.tar.gz", src)
    urllib.request.urlretrieve(f"{url}/releases/download/{LLAMA}/{LLAMA_BIN}", binary)
    with open(binary, "rb") as f:
        if hashlib.sha256(f.read()).hexdigest() != LLAMA_SHA256:
            raise RuntimeError("the llama.cpp download does not match its published checksum")
    for f, d in ((src, "src"), (binary, "bin")):
        with tarfile.open(f) as t:
            t.extractall(os.path.join(TMP, d), filter="data")
    tools = {"convert": find(os.path.join(TMP, "src"), "convert_hf_to_gguf.py")}
    root = os.path.dirname(tools["convert"])
    for where in ("bin", "build"):
        d = os.path.join(TMP, where)
        if where == "build":
            say("the release build does not start here; compiling llama.cpp")
            run(["cmake", "-S", root, "-B", d, "-DCMAKE_BUILD_TYPE=Release", "-DLLAMA_CURL=OFF", "-DLLAMA_OPENSSL=OFF"])
            run(["cmake", "--build", d, "-j", os.cpu_count() or 2, "--target", "llama-quantize", "llama-completion"])
        tools["quantize"], tools["complete"] = find(d, "llama-quantize"), find(d, "llama-completion")
        if tools["quantize"]:
            p = subprocess.run([tools["quantize"], "--help"], capture_output=True, text=True, errors="replace")
            if "Q4_K_M" in p.stdout + p.stderr:
                return tools
    raise RuntimeError("llama-quantize does not run on this machine")


def to_gguf(tools: dict, hf_dir: str, out: str) -> float:
    """Hugging Face folder -> 16-bit GGUF -> 4-bit GGUF. Returns the size in MB."""
    f16 = os.path.join(TMP, "f16.gguf")
    run([sys.executable, tools["convert"], hf_dir, "--outfile", f16, "--outtype", "f16"])
    run([tools["quantize"], f16, out, "Q4_K_M"])
    os.remove(f16)
    return round(os.path.getsize(out) / 1e6, 1)


def gguf_answer(tools: dict, gguf: str, prompt: str, n: int = 1024) -> str:
    f = os.path.join(TMP, "prompt.txt")
    with open(f, "w", encoding="utf8", newline="") as h:
        h.write(prompt)
    return run([tools["complete"], "-m", gguf, "-f", f, "-n", n, "-c", 2560, "--temp", "0", "--no-display-prompt",
                "-no-cnv"], timeout=600).stdout


# ---- training -------------------------------------------------------------------------------------------------
def fit_budget(model, params, items, pad, dev) -> int:
    """The largest batch size that fits this GPU, tried with the longest pairs."""
    longest = sorted(items, key=lambda x: -len(x[0]) - len(x[1]))
    for budget in (6000, 5000, 4000, 3000, 2000):
        n = max(1, budget // (len(longest[0][0]) + len(longest[0][1])))
        loss = None
        try:
            torch.cuda.reset_peak_memory_stats()
            with torch.autocast("cuda", dtype=torch.float16):
                loss, count = answer_loss(model, collate(longest[:n], pad, dev))
            (loss / count).backward()
            peak = torch.cuda.max_memory_allocated() / 1e9
            say(f"batch of {budget} tokens: peak {peak:.1f} GB")
            if peak < 11:
                return budget
        except torch.cuda.OutOfMemoryError:
            say(f"batch of {budget} tokens does not fit")
        finally:
            loss = None             # its graph holds the memory of the failed attempt
            for p in params:
                p.grad = None
            torch.cuda.empty_cache()
    raise RuntimeError("no batch size fits this GPU")


def evaluate(model, items, budget, pad, dev, amp) -> float:
    model.eval()
    total, count = 0.0, 0
    with torch.no_grad(), torch.autocast(dev.type, dtype=torch.float16, enabled=amp):
        for b in batches(items, budget):
            loss, n = answer_loss(model, collate([items[i] for i in b], pad, dev))
            total, count = total + loss.item(), count + n
    model.train()
    return total / count


def fit(model, train, val, pad, dev, budget, epochs=EPOCHS, lr=LR, step_tokens=STEP_TOKENS) -> tuple:
    """Trains the LoRA matrices; the best state by validation loss is put back at the end."""
    params = [p for p in model.parameters() if p.requires_grad]
    amp = dev.type == "cuda"
    opt = torch.optim.AdamW(params, lr=lr, weight_decay=0.01)
    scaler = torch.amp.GradScaler(dev.type, enabled=amp)
    accum = max(1, round(step_tokens / budget))
    rng = random.Random(1)
    plan = []
    for e in range(math.ceil(epochs)):
        bs = batches(train, budget, rng)
        plan += bs[: round(len(bs) * min(1.0, epochs - e))]
    steps = math.ceil(len(plan) / accum)
    warm = max(1, steps // 20)
    sched = torch.optim.lr_scheduler.LambdaLR(
        opt, lambda s: min((s + 1) / warm, max(0.02, (steps - s) / max(1, steps - warm))))
    log, best, state, seen, splits, t = [], float("inf"), lora_state(model), 0, 0, time.time()
    say(f"{len(plan)} batches, {steps} steps, {accum} batches per step")
    model.train()
    for s in range(steps):
        part = [[train[i] for i in b] for b in plan[s * accum:(s + 1) * accum]]
        count = sum(len(a) for b in part for _, a in b)
        total = 0.0
        for b in part:
            loss, n = backward(model, params, scaler, b, pad, dev, amp, count)
            total, splits = total + loss, splits + n
            seen += sum(len(p) + len(a) for p, a in b)
        scaler.unscale_(opt)
        norm = nn.utils.clip_grad_norm_(params, 1.0)
        scaler.step(opt)
        scaler.update()
        opt.zero_grad(set_to_none=True)
        sched.step()
        log.append({"step": s + 1, "loss": round(total / count, 5), "grad_norm": round(float(norm), 3)})
        late = (time.time() - T0) / 60 > MAX_MINUTES
        if (s + 1) % 25 == 0:
            rate = (s + 1) / (time.time() - t)
            say(f"step {s + 1}/{steps} loss {total / count:.4f} {seen / (time.time() - t):.0f} tokens/s, "
                f"about {(steps - s - 1) / rate / 60:.0f} min left"
                + (f", {splits} batches split" if splits else ""))
        if (s + 1) % EVAL_EVERY == 0 or s + 1 == steps or late:
            ev = evaluate(model, val, budget, pad, dev, amp)
            log.append({"step": s + 1, "eval_loss": ev})
            say(f"step {s + 1}: validation loss {ev:.6f}" + (" (best)" if ev < best else ""))
            if ev < best:
                best, state = ev, lora_state(model)
        if late:
            say("time limit reached, training stops here")
            break
    load_state(model, state)
    return best, log


def greedy(model, tok, rows, dev, size=10) -> list:
    """Plain greedy answers, several prompts at once (padding on the left)."""
    out = []
    order = sorted(range(len(rows)), key=lambda i: len(rows[i]["source"]))
    for k in range(0, len(order), size):
        part = order[k:k + size]
        ids = [tok(rows[i]["source"] + SEP, add_special_tokens=False)["input_ids"] for i in part]
        n = max(map(len, ids))
        x = torch.tensor([[tok.eos_token_id] * (n - len(p)) + p for p in ids], device=dev)
        m = torch.tensor([[0] * (n - len(p)) + [1] * len(p) for p in ids], device=dev)
        with torch.no_grad():
            g = model.generate(input_ids=x, attention_mask=m, max_new_tokens=1024, do_sample=False,
                               eos_token_id=tok.eos_token_id, pad_token_id=tok.eos_token_id)
        out += [(i, tok.decode(y[n:], skip_special_tokens=True)) for i, y in zip(part, g)]
    return [t for _, t in sorted(out)]


def main():
    from huggingface_hub import snapshot_download
    from safetensors.torch import save_file
    from transformers import AutoModelForCausalLM, AutoTokenizer
    dev = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    if dev.type == "cpu":
        sys.exit("no GPU in this kernel; check the phone verification on kaggle.com")
    data = os.environ.get("CB_DATA") or os.path.dirname(
        glob.glob("/kaggle/input/**/train.jsonl", recursive=True)[0])

    def load(name):
        with open(os.path.join(data, f"{name}.jsonl"), encoding="utf8") as f:
            return [json.loads(line) for line in f]

    train_rows, val_rows = load("train"), load("validation")
    random.Random(1).shuffle(val_rows)
    val_rows = val_rows[:800]                         # the same 800 the first model was selected on
    say(f"{torch.cuda.get_device_name(0)}; train {len(train_rows)} pairs, validation {len(val_rows)} pairs")
    base = snapshot_download(BASE, revision=REVISION, local_dir=os.path.join(TMP, "base"))
    tok = AutoTokenizer.from_pretrained(base)
    train, val = encode(tok, train_rows), encode(tok, val_rows)
    say("longest pair:", max(len(p) + len(t) for p, t in train), "tokens; all:", sum(len(p) + len(t) for p, t in train))

    # preflight: convert and run the untrained model, find the batch size
    tools = get_llama()
    probe = os.path.join(TMP, "probe.gguf")
    say("preflight: 4-bit base model is", to_gguf(tools, base, probe), "MB")
    try:
        say("preflight: it writes", repr(gguf_answer(tools, probe, "public class Loan {\n    private double ", 12)[:80]))
    except Exception as e:          # only the check at the end needs this program
        say("preflight: llama-completion did not run:", str(e)[:600])
    os.remove(probe)
    torch.manual_seed(1)
    model = AutoModelForCausalLM.from_pretrained(base, dtype=torch.float16, attn_implementation="sdpa").to(dev)
    params = add_lora(model)
    say(f"training {sum(p.numel() for p in params) / 1e6:.1f} million of "
        f"{sum(p.numel() for p in model.parameters()) / 1e6:.0f} million values")
    budget = fit_budget(model, params, train, tok.eos_token_id, dev)

    best, log = fit(model, train, val, tok.eos_token_id, dev, budget)
    minutes = round((time.time() - T0) / 60, 1)
    shutil.rmtree(OUT, ignore_errors=True)
    os.makedirs(OUT)
    save_file({k: v.half().contiguous() for k, v in lora_state(model).items()}, os.path.join(OUT, "lora.safetensors"))
    with open(os.path.join(OUT, "train_log.json"), "w") as f:
        json.dump(log, f, indent=1)
    info = {"base": BASE, "revision": REVISION, "method": f"LoRA r={RANK}, alpha={ALPHA}, learning rate {LR}",
            "trained_parameters": sum(p.numel() for p in params), "train_pairs": len(train_rows),
            "validation_pairs": len(val_rows), "epochs": EPOCHS, "batch_tokens": budget, "best_validation_loss": best,
            "minutes": minutes, "gpu_name": torch.cuda.get_device_name(0), "torch": torch.__version__,
            "transformers": __import__("transformers").__version__, "llama_cpp": LLAMA, "separator": SEP}

    def note(**kw):           # written after every step, so a later failure does not lose the earlier results
        info.update(kw)
        with open(os.path.join(OUT, "run.json"), "w") as f:
            json.dump(info, f, indent=1)

    note()
    merge_lora(model)
    model.eval()
    merged = os.path.join(TMP, "merged")
    model.save_pretrained(merged, safe_serialization=True)
    for name in ("tokenizer.json", "tokenizer_config.json", "vocab.json", "merges.txt", "generation_config.json"):
        shutil.copy(os.path.join(base, name), merged)
    try:
        gguf = os.path.join(OUT, "model-q4_k_m.gguf")
        note(gguf_mb=to_gguf(tools, merged, gguf))
        say("4-bit model:", info["gguf_mb"], "MB")
    except Exception:
        traceback.print_exc()
        shutil.copytree(merged, os.path.join(OUT, "merged"))      # so that only the conversion has to be repeated
        gguf = ""
    try:
        sample = val_rows[:100]
        got = greedy(model, tok, sample, dev)
        hits = [g.strip() == r["target"].strip() for g, r in zip(got, sample)]
        note(validation_exact_match_greedy=sum(hits) / len(hits), validation_sample=len(hits))
        say("validation units equal to the rules (16-bit, greedy):", sum(hits), "of", len(hits))
        if gguf:
            few = [r for r in sample if len(r["source"]) < 1500][:8]
            same = sum(gguf_answer(tools, gguf, r["source"] + SEP).strip().removesuffix("[end of text]").strip()
                       == r["target"].strip() for r in few)
            note(gguf_check=f"{same} of {len(few)}")
            say("the same with the 4-bit file:", same, "of", len(few))
    except Exception:
        traceback.print_exc()
    print(json.dumps(info, indent=1), flush=True)


if __name__ == "__main__":
    main()
