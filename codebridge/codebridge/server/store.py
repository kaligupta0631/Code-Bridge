"""Accounts, sessions, the job queue and usage counters, in one SQLite file (WAL) shared by the web and the
worker container. Limits are checked in the same transaction that uses them up, so two clicks (or two browser
tabs) cannot both pass. Passwords are kept as salted scrypt hashes, session tokens as SHA-256 hashes."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .config import Limits

DAY = 86400
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,31}")
MIN_PASSWORD, MAX_PASSWORD = 10, 200
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 5, "maxmem": 64 * 2 ** 20}
_HASHING = threading.Semaphore(2)     # 16 MB and some CPU each: sign-in requests must not add up
ACTIVE = ("queued", "running")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, pw TEXT NOT NULL,
    created REAL NOT NULL, disabled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS attempts (key TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS attempts_key ON attempts(key, at);
CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    project TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
    message TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, started REAL, finished REAL);
CREATE UNIQUE INDEX IF NOT EXISTS one_task_per_job ON tasks(job_id) WHERE status IN ('queued', 'running');
CREATE TABLE IF NOT EXISTS usage (user_id TEXT NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS usage_kind ON usage(kind, user_id, at);
"""


class Refused(Exception):
    """Not allowed, or over a limit. The message is written for the user."""


@dataclass(frozen=True)
class User:
    id: str
    name: str


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    with _HASHING:
        h = hashlib.scrypt(password.encode(), salt=salt, dklen=32, **SCRYPT)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def check_password(password: str, stored: str) -> bool:
    _, salt, want = stored.split("$")
    with _HASHING:
        h = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), dklen=32, **SCRYPT)
    return hmac.compare_digest(h, base64.b64decode(want))


_NOBODY = hash_password(secrets.token_hex(16))   # checked for unknown names, so they take as long as known ones


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Store:
    def __init__(self, path: str | Path, limits: Limits | None = None, clock=time.time):
        self.path, self.limits, self.clock = Path(path), limits or Limits.from_env(), clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            yield db
        finally:
            db.close()

    @contextmanager
    def _write(self):
        """One write transaction: what is checked in it cannot change before it ends."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------------ accounts
    def _throttle(self, db, key: str, limit: int, window: float, message: str) -> None:
        now = self.clock()
        db.execute("DELETE FROM attempts WHERE at < ?", (now - DAY,))
        n = db.execute("SELECT count(*) FROM attempts WHERE key = ? AND at > ?", (key, now - window)).fetchone()[0]
        if n >= limit:
            raise Refused(message)

    def sign_up(self, name: str, password: str, ip: str = "") -> User:
        name = name.strip()
        if not NAME.fullmatch(name):
            raise Refused("Choose a user name of 3 to 32 letters, digits, dots, dashes or underscores.")
        if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
            raise Refused(f"Choose a password of at least {MIN_PASSWORD} characters.")
        if name.lower() in password.lower():
            raise Refused("The password must not contain the user name.")
        pw = hash_password(password)
        user = User(uuid.uuid4().hex, name)
        with self._write() as db:
            self._throttle(db, f"signup:{ip}", self.limits.signups_per_address, DAY,
                           "Too many new accounts from this address today.")
            if db.execute("SELECT count(*) FROM users").fetchone()[0] >= self.limits.max_users:
                raise Refused("This server has reached its number of accounts. Ask its owner.")
            if db.execute("SELECT 1 FROM users WHERE name = ?", (name,)).fetchone():
                raise Refused("This user name is taken.")
            db.execute("INSERT INTO users (id, name, pw, created) VALUES (?, ?, ?, ?)", (user.id, name, pw, self.clock()))
            db.execute("INSERT INTO attempts VALUES (?, ?)", (f"signup:{ip}", self.clock()))
        return user

    def failed(self, ip: str, name: str = "") -> None:
        """Count a wrong password or sign-up code."""
        with self._write() as db:
            for key in filter(None, (f"ip:{ip}", name and f"user:{name.lower()}:{ip}", name and f"user:{name.lower()}")):
                db.execute("INSERT INTO attempts VALUES (?, ?)", (key, self.clock()))

    def check_throttle(self, ip: str, name: str = "") -> None:
        wait = "Too many attempts. Wait 15 minutes, then try again."
        with self._write() as db:
            self._throttle(db, f"ip:{ip}", self.limits.failures_per_address, 900, wait)
            if name:
                self._throttle(db, f"user:{name.lower()}:{ip}", 8, 900, wait)
                self._throttle(db, f"user:{name.lower()}", 60, 900, wait)

    def sign_in(self, name: str, password: str, ip: str = "") -> str:
        """The session token for the browser's cookie."""
        name = name.strip()[:64]
        self.check_throttle(ip, name)
        with self._db() as db:
            row = db.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()
        ok = check_password(password[:MAX_PASSWORD + 1], row["pw"] if row else _NOBODY)
        if not (row and ok) or row["disabled"]:
            self.failed(ip, name)
            raise Refused("Wrong user name or password.")
        return self.new_session(row["id"])

    def new_session(self, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        with self._write() as db:
            db.execute("DELETE FROM sessions WHERE expires < ?", (self.clock(),))
            db.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                       (_token_hash(token), user_id, self.clock() + self.limits.session_days * DAY))
        return token

    def session_user(self, token: str | None) -> User | None:
        if not token:
            return None
        with self._db() as db:
            row = db.execute("SELECT u.id, u.name FROM sessions s JOIN users u ON u.id = s.user_id "
                             "WHERE s.token = ? AND s.expires > ? AND u.disabled = 0",
                             (_token_hash(token), self.clock())).fetchone()
        return User(row["id"], row["name"]) if row else None

    def sign_out(self, token: str | None) -> None:
        if token:
            with self._write() as db:
                db.execute("DELETE FROM sessions WHERE token = ?", (_token_hash(token),))

    def users(self) -> list[dict]:
        with self._db() as db:
            return [dict(r) for r in db.execute(
                "SELECT id, name, created, disabled, (SELECT count(*) FROM jobs j WHERE j.user_id = users.id) AS jobs "
                "FROM users ORDER BY created")]

    def find_user(self, name: str) -> User:
        with self._db() as db:
            row = db.execute("SELECT id, name FROM users WHERE name = ?", (name,)).fetchone()
        if not row:
            raise Refused(f"No user {name!r}.")
        return User(row["id"], row["name"])

    def set_password(self, user: User, password: str) -> None:
        pw = hash_password(password)
        with self._write() as db:
            db.execute("UPDATE users SET pw = ? WHERE id = ?", (pw, user.id))
            db.execute("DELETE FROM sessions WHERE user_id = ?", (user.id,))

    def set_disabled(self, user: User, disabled: bool) -> None:
        with self._write() as db:
            db.execute("UPDATE users SET disabled = ? WHERE id = ?", (int(disabled), user.id))
            db.execute("DELETE FROM sessions WHERE user_id = ?", (user.id,))

    def delete_user(self, user: User) -> None:
        with self._write() as db:
            self._no_active(db, user)
            db.execute("DELETE FROM users WHERE id = ?", (user.id,))

    def forget_jobs(self, user: User) -> None:
        with self._write() as db:
            self._no_active(db, user)
            db.execute("DELETE FROM jobs WHERE user_id = ?", (user.id,))

    def _no_active(self, db, user: User) -> None:
        if db.execute("SELECT 1 FROM tasks WHERE user_id = ? AND status IN ('queued', 'running')", (user.id,)).fetchone():
            raise Refused("A job is still queued or running. Wait until it stops, then try again.")

    # ------------------------------------------------------------------ usage
    def _used(self, db, kind: str, user: User | None = None) -> int:
        where, args = ("AND user_id = ?", (user.id,)) if user else ("", ())
        return db.execute(f"SELECT count(*) FROM usage WHERE kind = ? AND at > ? {where}",
                          (kind, self.clock() - DAY, *args)).fetchone()[0]

    def _spend(self, db, user: User, kind: str, limit: int, what: str) -> None:
        if self._used(db, kind, user) >= limit:
            raise Refused(f"Daily limit reached: {limit} {what} in 24 hours. Try again tomorrow.")
        db.execute("DELETE FROM usage WHERE at < ?", (self.clock() - 7 * DAY,))
        db.execute("INSERT INTO usage VALUES (?, ?, ?)", (user.id, kind, self.clock()))

    def spend(self, user: User, kind: str) -> None:
        limit, what = {"upload": (self.limits.uploads_per_day, "uploads"),
                       "generate": (self.limits.generated_per_day, "generated projects"),
                       "analysis": (self.limits.analyses_per_day, "analyses")}[kind]
        with self._write() as db:
            self._spend(db, user, kind, limit, what)

    def migrations_left(self, user: User) -> int:
        with self._db() as db:
            return max(0, min(self.limits.migrations_per_day - self._used(db, "migration", user),
                              self.limits.server_migrations_per_day - self._used(db, "migration")))

    # ------------------------------------------------------------------ jobs and their tasks
    def enqueue(self, user: User, job_id: str, kind: str, payload: dict, project: str = "", migration: bool = False) -> int:
        """Queue one step of a job: `start` (or continue), or `decide` (a gate decision). `migration` marks a
        step that runs the model and the sandbox: it counts against the daily limits."""
        lim = self.limits
        with self._write() as db:
            job = db.execute("SELECT user_id FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None and kind == "start" and project:
                self._spend(db, user, "start", lim.starts_per_day, "new jobs")
                db.execute("INSERT INTO jobs VALUES (?, ?, ?, ?)", (job_id, user.id, project, self.clock()))
            elif job is None or job["user_id"] != user.id:
                raise Refused("This job does not exist.")
            if db.execute("SELECT 1 FROM tasks WHERE job_id = ? AND status IN ('queued', 'running')", (job_id,)).fetchone():
                raise Refused("This job is already running.")
            busy = db.execute("SELECT count(*) FROM tasks WHERE user_id = ? AND status IN ('queued', 'running')",
                              (user.id,)).fetchone()[0]
            if busy >= lim.active_jobs:
                raise Refused("Another job of yours is queued or running. Wait until it reaches its next gate.")
            if db.execute("SELECT count(*) FROM tasks WHERE status = 'queued'").fetchone()[0] >= lim.queue_max:
                raise Refused("The server is busy: the queue is full. Try again later.")
            if migration:
                if self._used(db, "migration") >= lim.server_migrations_per_day:
                    raise Refused("The server has reached its migrations for today. Try again tomorrow.")
                self._spend(db, user, "migration", lim.migrations_per_day, "migrations")
            return db.execute("INSERT INTO tasks (job_id, user_id, kind, payload, created) VALUES (?, ?, ?, ?, ?)",
                              (job_id, user.id, kind, json.dumps(payload), self.clock())).lastrowid

    def last_task(self, user: User, job_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM tasks WHERE job_id = ? AND user_id = ? ORDER BY id DESC LIMIT 1",
                             (job_id, user.id)).fetchone()
            if not row:
                return None
            ahead = db.execute("SELECT count(*) FROM tasks WHERE status = 'running' OR (status = 'queued' AND id < ?)",
                               (row["id"],)).fetchone()[0] if row["status"] == "queued" else 0
        return {**dict(row), "payload": json.loads(row["payload"]), "ahead": ahead}

    def jobs(self, user: User, limit: int = 50) -> list[dict]:
        """The user's jobs, newest first, with the payload that started them and the state of their last step."""
        with self._db() as db:
            return [{**dict(r), "start": json.loads(r["start"])} for r in db.execute(
                "SELECT j.id, j.project, j.created, "
                "(SELECT payload FROM tasks t WHERE t.job_id = j.id ORDER BY t.id LIMIT 1) AS start, "
                "(SELECT status FROM tasks t WHERE t.job_id = j.id ORDER BY t.id DESC LIMIT 1) AS step "
                "FROM jobs j WHERE j.user_id = ? ORDER BY j.created DESC LIMIT ?", (user.id, limit))]

    # ------------------------------------------------------------------ worker side
    def claim(self) -> dict | None:
        """The next task: one that a restart interrupted, then users who ran least in the last hour, then the oldest."""
        with self._write() as db:
            row = db.execute(
                "SELECT t.* FROM tasks t WHERE t.status = 'queued' ORDER BY t.attempts DESC, (SELECT count(*) FROM tasks r "
                "WHERE r.user_id = t.user_id AND r.started > ?), t.id LIMIT 1", (self.clock() - 3600,)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE tasks SET status = 'running', attempts = attempts + 1, started = ? WHERE id = ?",
                       (self.clock(), row["id"]))
        return self.task(row["id"])

    def task(self, task_id: int) -> dict:
        with self._db() as db:
            row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return {**dict(row), "payload": json.loads(row["payload"])}

    def finish(self, task_id: int, ok: bool, message: str = "") -> None:
        with self._write() as db:
            db.execute("UPDATE tasks SET status = ?, message = ?, finished = ? WHERE id = ?",
                       ("done" if ok else "failed", message, self.clock(), task_id))

    def recover(self) -> tuple[int, int]:
        """At worker start: tasks that ran when the server stopped go back to the queue, once each."""
        with self._write() as db:
            failed = db.execute("UPDATE tasks SET status = 'failed', finished = ?, message = 'The server stopped twice "
                                "during this step.' WHERE status = 'running' AND attempts >= 2", (self.clock(),)).rowcount
            again = db.execute("UPDATE tasks SET status = 'queued' WHERE status = 'running'").rowcount
        return again, failed
