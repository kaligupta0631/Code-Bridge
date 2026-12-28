"""Multi-user server mode (docs/deploy.md). Off by default: the app and the CLI on a laptop do not use it.

  config.py   limits, read from environment variables
  store.py    accounts, sessions, job queue and usage counters in one SQLite file
  space.py    one folder per user: projects, jobs, checkpoints
  uploads.py  safe unpacking of uploaded .zip projects
  worker.py   runs queued jobs, one process per job; project code only in locked-down containers
  web.py      sign-in pages and the check in front of every request (server_app.py)
  ui.py       the parts of app.py that only exist on the server
  admin.py    command line for the server's owner
"""
from __future__ import annotations

import os


def server_mode() -> bool:
    return os.environ.get("CODEBRIDGE_SERVER") == "1"
