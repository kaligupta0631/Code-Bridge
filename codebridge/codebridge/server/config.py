"""Server settings. Every limit is an environment variable, so the owner changes them in deploy/.env."""
from __future__ import annotations

import os
from dataclasses import dataclass, fields
from pathlib import Path


def data_dir() -> Path:
    return Path(os.environ.get("CODEBRIDGE_DATA", "workspace/server")).resolve()


@dataclass(frozen=True)
class Limits:
    """What one user, and all users together, may use. Read from CODEBRIDGE_<NAME>, e.g.
    CODEBRIDGE_MIGRATIONS_PER_DAY. `per_day` limits count the last 24 hours."""
    max_users: int = 100
    migrations_per_day: int = 5            # per user: runs of the model, the build and the sandbox
    server_migrations_per_day: int = 40    # all users together
    starts_per_day: int = 20               # per user: new jobs (analysis and plan, up to gate 1)
    active_jobs: int = 1                   # per user: queued or running at the same time
    queue_max: int = 20                    # all users: jobs waiting
    uploads_per_day: int = 20
    generated_per_day: int = 30
    analyses_per_day: int = 50
    storage_mb: int = 300                  # per user
    upload_mb: int = 20                    # the .zip
    unpacked_mb: int = 100                 # its contents
    upload_files: int = 5000
    task_minutes: int = 45                 # a job is stopped after this long
    session_days: int = 7
    signups_per_address: int = 5           # new accounts from one internet address
    failures_per_address: int = 30         # wrong passwords or sign-up codes in 15 minutes

    @classmethod
    def from_env(cls) -> "Limits":
        given = {f.name: os.environ.get(f"CODEBRIDGE_{f.name.upper()}") for f in fields(cls)}
        return cls(**{k: int(v) for k, v in given.items() if v})
