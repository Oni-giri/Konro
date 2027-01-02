"""Transfer only declared artifacts through the authenticated provider connection.

The job never receives a Konro URL, provider key or storage access token. Each
attempt gets a fresh act artifact server seeded with its own inputs. Retention
uses the existing quotas, expiration and run access rules.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import stat
import struct
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING

from act_ci.artifacts import MIB, ArtifactStore, _valid_part
from act_ci.group_graph import _ARTIFACT
from act_ci.workflow_yaml import WorkflowRefused

if TYPE_CHECKING:
    from act_ci.overflow import Machine

_CHUNK = 512 * 1024
_LIMIT = 32 * MIB
_MAX_FILES = 4096
_MAX_DIRECTORY = 2 * MIB
_INVALID = "Missing, expired, oversized or invalid dependency artifact."


def _path(root: Path, name: str) -> Path:
    if not _ARTIFACT.fullmatch(name) or ".." in name:
        raise WorkflowRefused(_INVALID)
    return root / "1" / name / (name + ".zip")


@contextmanager
def _uploaded(root: Path, name: str) -> Iterator[IO[bytes]]:
    """Do not follow even a directory link from the artifact server."""
    path = _path(root, name)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, flags)
    try:
        for folder in path.relative_to(root).parts[:-1]:
            child = os.open(folder, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise WorkflowRefused(_INVALID)
            yield stream
    finally:
        os.close(directory)


def _normalize(stream: IO[bytes], target: Path, limit: int, expanded: int) -> int:
    """Rebuild a ZIP from regular files only, never extract onto the server.

    Cap the central directory before zipfile materializes entries. A newly
    written archive also removes conflicting local headers and extra fields.
    """
    size = stream.seek(0, os.SEEK_END)
    if not 22 <= size <= limit:
        raise WorkflowRefused(_INVALID)
    # ZIP64 can supply a second directory size. It is not needed at this limit.
    if size >= 42:
        stream.seek(-42, os.SEEK_END)
        if stream.read(4) == b"PK\x06\x07":
            raise WorkflowRefused(_INVALID)
    stream.seek(-22, os.SEEK_END)
    signature, disk, first, count, total, length, offset, comment = struct.unpack("<4s4H2LH", stream.read(22))
    if (signature != b"PK\x05\x06" or disk or first or comment or total != count or not 1 <= count <= _MAX_FILES
            or length > _MAX_DIRECTORY or offset + length + 22 != size):
        raise WorkflowRefused(_INVALID)
    stream.seek(0)
    target.parent.mkdir(parents=True, exist_ok=True)
    names: set[str] = set()
    with zipfile.ZipFile(stream) as source, zipfile.ZipFile(target, "x", compression=zipfile.ZIP_DEFLATED) as dest:
        if len(source.filelist) != count:
            raise WorkflowRefused(_INVALID)
        for item in source.infolist():
            name = item.orig_filename
            parts = name.rstrip("/").split("/")
            kind = stat.S_IFMT(item.external_attr >> 16)
            if (
                len(name) > 1024 or len(parts) > 32 or name != item.filename or ":" in name or "\\" in name
                or any(not _valid_part(part) or part.endswith((".", " ")) for part in parts)
                or item.flag_bits & 1 or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or kind not in (0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG)
                or name.casefold() in names
            ):
                raise WorkflowRefused(_INVALID)
            names.add(name.casefold())
            if item.is_dir():
                continue
            if item.file_size > expanded:
                raise WorkflowRefused(_INVALID)
            with source.open(item) as incoming, dest.open(name, "w") as outgoing:
                while data := incoming.read(_CHUNK):
                    expanded -= len(data)
                    if expanded < 0:
                        raise WorkflowRefused(_INVALID)
                    outgoing.write(data)
        if not dest.filelist:
            raise WorkflowRefused(_INVALID)
    return expanded


def verify_uploads(folder: Path, names: list[str], maximum: int) -> dict[str, str]:
    """Only a successful producer can publish. Do not retain partial or unverified files."""
    remaining = min(maximum, _LIMIT)
    expanded = min(maximum, 64 * MIB)
    digests: dict[str, str] = {}
    pending = folder / "checked"
    try:
        for name in names:
            target = _path(pending, name)
            with _uploaded(folder / "graph", name) as stream:
                expanded = _normalize(stream, target, remaining, expanded)
            remaining -= target.stat().st_size
            if remaining < 0:
                raise WorkflowRefused(_INVALID)
            with target.open("rb") as stream:
                digests[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    except Exception:  # noqa: BLE001 - never include untrusted names, member data or provider detail
        raise WorkflowRefused(_INVALID) from None
    return digests


def stage(store: ArtifactStore, execution: str, folder: Path, expected: set[str]) -> None:
    """Re-authorize each input against the consumer's persisted parent or partial origin."""
    with store.db.connection() as conn:
        rows = conn.execute(
            """SELECT i.name,f.digest,k.id,k.run_id,k.created_at,k.size_bytes
               FROM graph_reads i JOIN group_attempts a ON a.execution_id=i.consumer
               JOIN graph_jobs j ON j.parent=a.parent_id AND j.job=a.job
               LEFT JOIN graph_files f ON f.parent=i.source AND f.name=i.name
                 AND i.source=COALESCE(j.source,j.parent)
               LEFT JOIN run_artifacts k ON k.run_id=f.producer AND k.artifact_name=i.name AND k.path=i.name||'.zip'
               WHERE i.consumer=?""", (execution,),
        ).fetchall()
    if not store.enabled or len(rows) != len(expected) or {row["name"] for row in rows} != expected:
        raise WorkflowRefused(_INVALID)
    remaining = min(store.run_max_bytes, _LIMIT)
    try:
        for row in rows:
            if not row["id"] or not row["digest"] or row["size_bytes"] > remaining:
                raise WorkflowRefused(_INVALID)
            kept = store.get_file(row["run_id"], row["id"])
            expiry = store.expires_at(row["created_at"])
            if not kept or (expiry and datetime.fromisoformat(expiry) <= datetime.now(UTC)):
                raise WorkflowRefused(_INVALID)
            digest = hashlib.sha256()
            target = _path(folder / "graph", row["name"])
            target.parent.mkdir(parents=True, exist_ok=True)
            with store.open_file(kept) as source, target.open("xb") as dest:
                while data := source.read(_CHUNK):
                    remaining -= len(data)
                    if remaining < 0:
                        raise WorkflowRefused(_INVALID)
                    digest.update(data)
                    dest.write(data)
            if digest.hexdigest() != row["digest"]:
                raise WorkflowRefused(_INVALID)
    except (OSError, ValueError, TypeError, OverflowError):
        raise WorkflowRefused(_INVALID) from None


async def pull(
    machine: Machine, folder: Path, names: list[str], maximum: int, authorized: Callable[[], bool],
) -> None:
    remaining = min(maximum, _LIMIT)
    for name in names:
        if remaining <= 0 or not authorized():
            raise WorkflowRefused(_INVALID)
        path = _path(folder / "graph", name)
        header = await machine.artifact(name, remaining, -1)
        matched = re.fullmatch(r"([1-9][0-9]{0,8}) ([0-9a-f]{64})\n?", header)
        if not matched or (size := int(matched[1])) > remaining:
            raise WorkflowRefused(_INVALID)
        path.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with path.open("xb") as dest:
            for index in range((size + _CHUNK - 1) // _CHUNK):
                if not authorized():
                    raise WorkflowRefused(_INVALID)
                encoded = await machine.artifact(name, remaining, index)
                if len(encoded) > 768 * 1024:
                    raise WorkflowRefused(_INVALID)
                try:
                    data = base64.b64decode("".join(encoded.split()), validate=True)
                except ValueError:
                    raise WorkflowRefused(_INVALID) from None
                if len(data) != min(_CHUNK, size - index * _CHUNK):
                    raise WorkflowRefused(_INVALID)
                digest.update(data)
                dest.write(data)
        if digest.hexdigest() != matched[2]:
            raise WorkflowRefused(_INVALID)
        remaining -= size
