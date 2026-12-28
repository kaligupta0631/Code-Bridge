"""The parts of app.py that exist only on the server: who is signed in, their folder, uploads, and jobs that run
in the worker instead of in the page. Everything here runs on the server; the browser only gets the result."""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass

import streamlit as st

from ..pipeline.graph import build_graph, job_config, job_result, job_status, sqlite_checkpointer
from .config import data_dir  # noqa: F401  (used by app.py)
from .space import UserSpace
from .store import ACTIVE, Refused, User
from .uploads import unpack
from .web import get_store, session_cookie
from .worker import alive, gate_key

# agents after gate 1: they run the model, the builds and the sandbox
HEAVY = {"transformation", "security_scan", "test_sandbox"}


def session_token() -> str | None:
    return st.context.cookies.get(session_cookie())


@st.cache_resource(max_entries=30, ttl="1h", show_spinner=False)
def _graph(user_id: str):
    return build_graph(sqlite_checkpointer(UserSpace(user_id).create().checkpoints))


@dataclass
class Me:
    user: User
    space: UserSpace

    # ------------------------------------------------------------------ limits
    def allow(self, kind: str | None = None) -> bool:
        """Check the storage limit and use up one of a daily allowance. Shows the reason when refused."""
        store = get_store()
        try:
            if self.space.size() > store.limits.storage_mb * 2 ** 20:
                raise Refused(f"Your projects and jobs use more than {store.limits.storage_mb} MB. "
                              "Delete them under Account to continue.")
            if kind:
                store.spend(self.user, kind)
        except Refused as ex:
            st.error(str(ex))
            return False
        return True

    # ------------------------------------------------------------------ jobs
    def graph(self):
        return _graph(self.user.id)

    def jobs(self) -> list[dict]:
        """Like pipeline.graph.list_jobs, but from the queue: a job is listed before its first step ran."""
        out = []
        for j in get_store().jobs(self.user):
            row = {"thread_id": j["id"], "project": j["project"], "project_dir": j["start"]["project_dir"], "next": [],
                   "updated": time.strftime("%Y-%m-%dT%H:%M", time.localtime(j["created"]))}
            status = (j["step"] if j["step"] in ACTIVE else "stopped" if j["step"] == "failed" else
                      job_status(self.graph(), job_config(j["id"]))["status"])
            out.append({**row, "status": status})
        return out

    def result(self, job: dict) -> dict:
        return job_result(self.graph(), job)

    def task(self, job: dict) -> dict | None:
        return get_store().last_task(self.user, job["configurable"]["thread_id"])

    def running(self, job: dict) -> bool:
        t = self.task(job)
        return bool(t) and t["status"] in ACTIVE

    def _queue(self, job: dict, kind: str, payload: dict, **kw) -> bool:
        try:
            get_store().enqueue(self.user, job["configurable"]["thread_id"], kind, payload, **kw)
        except Refused as ex:
            st.error(str(ex))
            return False
        return True

    def start(self, project, tests: bool) -> dict | None:
        project = self.space.project(project)
        job = job_config(str(uuid.uuid4()))
        ok = self.allow() and self._queue(job, "start", {"project_dir": str(project), "tests": tests}, project=project.name)
        return job if ok else None

    def resume(self, job: dict) -> bool:
        """Go on with a job whose step failed or was stopped."""
        heavy = bool(set(self.graph().get_state(job).next) & HEAVY)
        start = next((j["start"] for j in get_store().jobs(self.user, 1000) if j["id"] == job["configurable"]["thread_id"]), None)
        return bool(start) and self._queue(job, "start", start, migration=heavy)

    def decide(self, job: dict, result: dict, payload: dict, decision: dict) -> bool:
        return self.allow() and self._queue(job, "decide", {"gate_key": gate_key(result, payload), "decision": decision},
                                            migration=payload["gate"] == 1 and decision["approved"])

    @st.fragment(run_every="4s")
    def progress(self, job: dict) -> None:
        """Queue position or agent log while the worker has the job; the page reloads when it is done."""
        t = self.task(job)
        if not t or t["status"] not in ACTIVE:
            st.rerun()
        jid = job["configurable"]["thread_id"][:8]
        if t["status"] == "queued":
            st.info(f"**{jid}** is in the queue, {t['ahead']} job(s) ahead of it. You can close this page; the job stays.")
        else:
            st.info(f"**{jid}** is running. A step takes from a few seconds to about 10 minutes. You can close this "
                    "page and open the job again later.")
        if not alive():
            st.warning("The server's worker does not answer at the moment. Your job is saved and will run when it is back.")
        events = self.result(job).get("events", [])
        if events:
            st.dataframe(events, width="stretch", hide_index=True)

    # ------------------------------------------------------------------ sidebar
    def upload(self) -> str | None:
        """The upload form; returns the new project's folder."""
        lim = get_store().limits
        with st.form("upload", clear_on_submit=True):
            f = st.file_uploader("Or upload a Maven project (.zip)", type="zip", max_upload_size=lim.upload_mb,
                                 help="pom.xml at the top, sources under src/main/java. Only source and text files are kept. "
                                      "Remove passwords and keys from the project first.")
            sent = st.form_submit_button("Add project", width="stretch")
        if not (sent and f):
            return None
        if f.size > lim.upload_mb * 2 ** 20:
            st.error(f"The archive is larger than {lim.upload_mb} MB.")
        elif self.allow("upload"):
            try:
                r = unpack(f, f.name, self.space.uploads, lim)
            except Refused as ex:
                st.error(str(ex))
            else:
                st.success(f"{r['files']} files uploaded" + (f", {r['skipped']} other files left out" if r["skipped"] else "") + ".")
                return str(r["project"])
        return None

    def account(self) -> None:
        store = get_store()
        st.write(f"Signed in as **{self.user.name}**")
        st.caption(f"{store.migrations_left(self.user)} of {store.limits.migrations_per_day} migrations left in 24 hours")
        if st.button("Sign out", key="sign_out", width="stretch"):
            store.sign_out(session_token())
            st.rerun()
        with st.expander("Account"):
            st.caption(f"Your projects and jobs use {self.space.size() / 2 ** 20:.0f} of {store.limits.storage_mb} MB. "
                       "Only you can open them.")
            sure = st.checkbox("I want to delete all my projects and jobs. This cannot be undone.", key="sure_delete")
            if st.button("Delete my data", key="delete_data", disabled=not sure):
                try:
                    store.forget_jobs(self.user)
                except Refused as ex:
                    st.error(str(ex))
                    return
                self.graph().checkpointer.conn.close()
                _graph.clear(self.user.id)
                self.space.clear()
                st.session_state.clear()
                st.rerun()


def require_user() -> Me:
    """The signed-in user. Checked on every run of the page, so signing out or disabling an account works at once."""
    user = get_store().session_user(session_token())
    if user is None:
        st.info("You are signed out. [Sign in](/login)")
        st.stop()
    return Me(user, UserSpace(user.id).create())
