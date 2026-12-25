import os
import tempfile

# The suite never calls OSV-Scanner or Semgrep (network, speed): the security agent uses its offline
# fallback. tests/test_security.py covers the scanner adapters with recorded tool output.
os.environ.setdefault("CODEBRIDGE_SCANNERS", "off")
# Pipeline checkpoints and sandbox recordings go to a fresh folder, never into workspace/.
_tmp = tempfile.mkdtemp(prefix="codebridge-tests-")
os.environ.setdefault("CODEBRIDGE_CHECKPOINTS", os.path.join(_tmp, "checkpoints.sqlite"))
os.environ.setdefault("CODEBRIDGE_SANDBOX_CACHE", os.path.join(_tmp, "sandbox"))
# The pipeline tests run the rules only, even where a trained model is installed in models/; the model
# path is tested with stand-in models (tests/test_model.py).
os.environ["CODEBRIDGE_MODEL"] = os.path.join(_tmp, "no-model")
