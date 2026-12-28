"""CodeBridge for several users:   streamlit run server_app.py      (settings: docs/deploy.md)

app.py behind sign-in. On your own computer use `streamlit run app.py`, which needs no account."""
import os
from pathlib import Path

os.environ["CODEBRIDGE_SERVER"] = "1"
os.umask(0o077)     # files of the web process are readable by its own user only

import streamlit as st  # noqa: E402
from starlette.middleware import Middleware  # noqa: E402

from codebridge.server.web import ROUTES, RequireSession  # noqa: E402

app = st.App(str(Path(__file__).with_name("app.py")), routes=ROUTES, middleware=[Middleware(RequireSession)])
