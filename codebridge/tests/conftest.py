import os
import tempfile

# The suite never calls OSV-Scanner or Semgrep (network, speed): the security agent uses its offline
# fallback. tests/test_security.py covers the scanner adapters with recorded tool output.
os.environ.setdefault("CODEBRIDGE_SCANNERS", "off")
# Pipeline checkpoints and sandbox recordings go to a fresh folder, never into workspace/.
_tmp = tempfile.mkdtemp(prefix="codebridge-tests-")
os.environ.setdefault("CODEBRIDGE_CHECKPOINTS", os.path.join(_tmp, "checkpoints.sqlite"))
os.environ.setdefault("CODEBRIDGE_SANDBOX_CACHE", os.path.join(_tmp, "sandbox"))
