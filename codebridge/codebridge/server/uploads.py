"""Unpack an uploaded .zip as a project. The archive is untrusted: names, sizes and contents are all checked.

Only source and text files are kept, under names checked one by one. Archives cannot write outside their
folder, bring links or programs, or grow beyond the limits (zip bombs are measured while unpacking, not by the
sizes they state). Nothing here runs the project: that happens later, in a container."""
from __future__ import annotations

import re
import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET

from .config import Limits
from .store import Refused

KEEP = {".java", ".xml", ".properties", ".sql", ".jsp", ".jspf", ".jspx", ".xhtml", ".tag", ".tld", ".html", ".css",
        ".js", ".txt", ".md", ".yml", ".yaml", ".json", ".xsd", ".wsdl"}
# files with a meaning for CodeBridge's own generated projects: ground truth, and requests to send to the app
RESERVED = {"ground_truth.json", "golden_master", "analysis.json", "score.json"}
SKIP_DIRS = {"target", "build", "bin", "node_modules", "__MACOSX"}     # and every hidden one: .git, .idea, and .mvn,
# whose files make Maven load extra code
PART = re.compile(r"[A-Za-z0-9_$@+ .()\-]{1,120}")
CHUNK = 1 << 16


def safe_name(filename: str) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", Path(filename).stem.lower()).strip("-")[:40].strip("-")
    return stem or "project"


def _path(info: zipfile.ZipInfo) -> PurePosixPath | None:
    """The entry's relative path if it is a file to keep, else None. Refuses names that try to escape."""
    raw = info.filename
    if "\\" in raw or raw.startswith("/") or "\0" in raw or re.match(r"[A-Za-z]:", raw) or ".." in raw.split("/"):
        raise Refused(f"The archive contains an unsafe path: {raw[:80]!r}")
    if info.is_dir() or (info.external_attr >> 16) & 0o170000 == 0o120000:      # folders, symbolic links
        return None
    p = PurePosixPath(raw)
    if len(p.parts) > 25 or any(x in SKIP_DIRS or x.startswith(".") or not PART.fullmatch(x) or x.endswith((".", " ")) for x in p.parts):
        return None
    return p if p.suffix.lower() in KEEP else None


def unpack(file, filename: str, uploads: Path, limits: Limits) -> dict:
    """Unpack into a new folder of `uploads`: {project, files, skipped, bytes}."""
    try:
        z = zipfile.ZipFile(file)
        entries = z.infolist()
    except (zipfile.BadZipFile, NotImplementedError, OSError, ValueError):
        raise Refused("This is not a .zip archive.") from None
    if len(entries) > limits.upload_files * 4:
        raise Refused(f"The archive has too many entries ({len(entries):,}).")
    files = [(i, p) for i in entries if (p := _path(i)) is not None]
    if len(files) > limits.upload_files:
        raise Refused(f"The project has too many files ({len(files):,}; the limit is {limits.upload_files:,}).")
    tops = {p.parts[0] for _, p in files if len(p.parts) > 1}
    strip = 1 if len(tops) == 1 and all(len(p.parts) > 1 for _, p in files) and "src" not in tops else 0
    tmp = Path(tempfile.mkdtemp(prefix=".unpack-", dir=uploads))
    total = written = 0
    try:
        for info, p in files:
            parts = p.parts[strip:]
            if parts[0] in RESERVED or parts[-1] in RESERVED:
                continue
            dst = tmp.joinpath(*parts)
            if not dst.resolve().is_relative_to(tmp.resolve()):
                raise Refused("The archive contains an unsafe path.")
            data = bytearray()
            with z.open(info) as src:
                while chunk := src.read(CHUNK):
                    data += chunk
                    total += len(chunk)
                    if total > limits.unpacked_mb * 2 ** 20:
                        raise Refused(f"The project is larger than {limits.unpacked_mb} MB unpacked.")
            content = bytes(data)
            if dst.suffix.lower() == ".xml" and b"<!ENTITY" in content.replace(b"\0", b"").upper():
                raise Refused(f"{p.name} declares XML entities, which are not accepted.")
            if dst.suffix.lower() == ".java":           # old projects are often Latin-1; the pipeline reads UTF-8
                try:
                    content.decode("utf-8")
                except UnicodeDecodeError:
                    content = content.decode("latin-1").encode("utf-8")
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(content)
            written += 1
        _check_project(tmp)
        name = f"{safe_name(filename)}-{uuid.uuid4().hex[:6]}"
        tmp.rename(uploads / name)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, OSError, ValueError) as ex:
        # RuntimeError: encrypted entries. Keep the reason out of the page, it can name server paths.
        raise Refused("The archive could not be read. Is it damaged or protected by a password?") from ex
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        z.close()
    return {"project": uploads / name, "files": written, "bytes": total,
            "skipped": sum(not i.is_dir() for i in entries) - written}


def _check_project(root: Path) -> None:
    if not (root / "pom.xml").is_file():
        raise Refused("No pom.xml at the top of the archive. CodeBridge migrates Maven projects.")
    if not any(root.glob("**/src/main/java/**/*.java")):
        raise Refused("No Java sources under src/main/java.")
    for x in root.rglob("*.xml"):
        if x.name in ("pom.xml", "web.xml", "struts-config.xml"):
            try:
                ET.parse(x)
            except ET.ParseError as ex:
                raise Refused(f"{x.name} is not valid XML ({ex}).") from None
