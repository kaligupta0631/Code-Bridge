"""One private folder per user. Every path the app or the worker uses for a user comes from here."""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from .config import data_dir

USER_ID = re.compile(r"[0-9a-f]{32}")
JOB_ID = re.compile(r"[0-9a-f-]{36}")


class UserSpace:
    def __init__(self, user_id: str, root: Path | None = None):
        if not USER_ID.fullmatch(user_id):
            raise ValueError("bad user id")
        self.root = (root or data_dir()) / "users" / user_id
        self.generated, self.uploads = self.root / "generated", self.root / "uploads"
        self.checkpoints = self.root / "checkpoints.sqlite"

    def create(self) -> "UserSpace":
        for d in (self.root, self.generated, self.uploads):
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700)
        return self

    def job_dirs(self, job_id: str, project: str) -> tuple[Path, Path]:
        """(staging, output) of one job. Jobs never share a folder, even for the same project."""
        if not JOB_ID.fullmatch(job_id):
            raise ValueError("bad job id")
        name = project.replace("legacy", "modern")
        return self.root / "jobs" / job_id / "staging" / name, self.root / "jobs" / job_id / "migrated" / name

    def projects(self) -> list[Path]:
        return sorted(p for d in (self.generated, self.uploads) if d.is_dir() for p in d.iterdir()
                      if p.is_dir() and not p.name.startswith("."))

    def project(self, path: str | Path) -> Path:
        """A project of this user, or an error: never a path from anywhere else."""
        p = Path(path).resolve()
        if p.parent not in (self.generated.resolve(), self.uploads.resolve()) or not p.is_dir():
            raise ValueError("not a project of this user")
        return p

    def size(self) -> int:
        return sum(f.stat().st_size for f in self.root.rglob("*") if f.is_file() and not f.is_symlink())

    def clear(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
