"""FR-M4, the second model: its local llama.cpp client (with a stand-in server) and the LoRA training code.
No model, no llama.cpp and no network are needed."""
import importlib.util
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from codebridge.transform.model_transformer import Rejected

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "training" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


gm = load("gguf_model")


@contextmanager
def fake_llama(answer):
    """Streams answer(prompt) word by word, as llama-server does. answer returns (text, stop_type)."""
    asked = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()
            if self.path == "/tokenize":
                self.wfile.write(json.dumps({"tokens": body["content"].split()}).encode())
                return
            asked.append(body)
            text, why = answer(body["prompt"])
            try:
                for part in text.replace(", ", ", \0").split("\0"):
                    self.wfile.write(f"data: {json.dumps({'content': part, 'stop': False})}\n\n".encode())
                last = {"content": "", "stop": True, "stop_type": why, "tokens_predicted": 5}
                self.wfile.write(f"data: {json.dumps(last)}\n\n".encode())
            except OSError:         # the client stopped reading, as it does when a VALUES list runs over
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_port, asked
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_draft_is_read_and_a_repeated_unit_is_asked_once():
    with fake_llama(lambda p: ("return x;", "eos")) as (port, asked):
        m = gm.GgufTransformer(ROOT, port=port)
        assert m.translate(["a", "a", "b"]) == ["return x;"] * 3
        assert [a["prompt"] for a in asked] == ["a" + gm.SEP, "b" + gm.SEP]
        assert asked[0]["temperature"] == 0 and not m.repaired


def test_long_units_and_unfinished_drafts_are_rejected():
    with fake_llama(lambda p: ("int a", "limit")) as (port, asked):
        m = gm.GgufTransformer(ROOT, port=port)
        long, cut = m.translate(["x " * (gm.MAX_PROMPT + 1), "y"])
        assert isinstance(long, Rejected) and long.reason == "unit too long"
        assert isinstance(cut, Rejected) and cut.reason == "draft truncated"
        assert len(asked) == 1


def test_an_insert_gets_one_placeholder_per_column():
    source = 'String q = "INSERT INTO t (a, b, c) VALUES (?, ?, ?)");'
    head = 'String q = "INSERT INTO t (a, b, c) VALUES ('

    def answer(prompt):
        if prompt.endswith('VALUES (?, ?, ?)");'):        # goes on after the closed list
            return "\nrun(q);", "eos"
        return head + "?, " * 40, "limit"

    with fake_llama(answer) as (port, asked):
        m = gm.GgufTransformer(ROOT, port=port)
        assert m.translate([source]) == [source + "\nrun(q);"]
        assert m.repairs["placeholder runs closed"] == 1 and m.repaired == {source} and len(asked) == 2
    with fake_llama(lambda p: (head + '?, ?)");', "eos")) as (port, _):
        m = gm.GgufTransformer(ROOT, port=port)
        assert m.translate([source]) == [source] and m.repairs["placeholder counts filled"] == 1 and m.repaired == {source}


def test_both_scripts_use_the_same_separator():
    line = next(x for x in (ROOT / "training" / "train_qwen_kaggle.py").read_text(encoding="utf8").splitlines()
                if x.startswith("SEP ="))
    assert json.loads(line.split("=", 1)[1].split("#")[0]) == gm.SEP


def test_lora_learns_and_merging_keeps_the_answers():
    torch = pytest.importorskip("torch")
    t = load("train_qwen_kaggle")
    torch.manual_seed(1)

    class Tiny(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.q_proj, self.lm_head = torch.nn.Linear(6, 6), torch.nn.Linear(6, 4)

        def forward(self, x):
            return self.lm_head(torch.tanh(self.q_proj(x)))

    m, x = Tiny(), torch.randn(16, 6)
    before, params = m(x), t.add_lora(m)
    assert len(params) == 2 and torch.allclose(m(x), before)        # B starts at zero; only q_proj is a target
    opt, want = torch.optim.Adam(params, lr=0.05), torch.randint(0, 4, (16,))
    first = torch.nn.functional.cross_entropy(m(x), want)
    for _ in range(60):
        opt.zero_grad()
        loss = torch.nn.functional.cross_entropy(m(x), want)
        loss.backward()
        opt.step()
    assert loss < first * 0.8
    after = m(x)
    t.merge_lora(m)
    assert isinstance(m.q_proj, torch.nn.Linear) and torch.allclose(m(x), after, atol=1e-5)
    items = [([1] * n, [2] * (n % 5 + 1)) for n in range(1, 40)]
    groups = t.batches(items, 100)
    assert sorted(i for g in groups for i in g) == list(range(len(items)))
    assert all(len(g) * max(sum(map(len, items[i])) for i in g) <= 100 for g in groups)
