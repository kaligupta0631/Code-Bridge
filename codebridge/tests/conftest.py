import os

# The suite never calls OSV-Scanner or Semgrep (network, speed): the security agent uses its offline
# fallback. tests/test_security.py covers the scanner adapters with recorded tool output.
os.environ.setdefault("CODEBRIDGE_SCANNERS", "off")
