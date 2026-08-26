"""Durable atomic JSON publication for coherence artifacts (S01 §9.1, W2).

``atomic_write_json_durable`` is the coherence authority for durable JSON
publication.  It VERIFY-AND-EXTENDS the audited
``carto_job_governance.atomic_write_json`` contract (same-directory unique
temp naming, flush+fsync, bounded Windows replace retry, own-temp cleanup,
never-in-place) with:

- injectable filesystem operations (``fs_ops``) so fault tests can die at
  named boundaries without monkey-patching module state;
- best-effort/portable parent-directory durability sync where supported,
  with explicit documented Windows behavior.

The existing ``carto_job_governance.atomic_write_json`` callable surface is
untouched; this module does not modify it.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from .errors import JournalPublicationError

_REPLACE_RETRY_SECONDS = 2.0
_REPLACE_RETRY_POLL_SECONDS = 0.005


# @beacon[
#   id=coherence@durable-io,
#   slice_labels=nexus--architecture,carto-governance,core-v1-keep,
#   kind=ast,
#   comment=S01 durable JSON writer: temp+fsync+atomic-replace with bounded Windows retry, injectable fs seams for fault injection, best-effort parent-dir durability, never-in-place fallback.,
# ]
@dataclass(frozen=True)
class DurableFileOps:
    """Injectable filesystem operations for the durable writer.

    Every operation defaults to the real OS primitive.  Fault tests wrap or
    replace individual operations to inject failures at named boundaries.
    """

    write_fsync: Callable[[Path, str], None] | None = None
    replace: Callable[[Path, Path], None] | None = None
    dir_sync: Callable[[Path], None] | None = None
    mkdir: Callable[[Path], None] | None = None
    unlink: Callable[[Path], None] | None = None
    sleep: Callable[[float], None] | None = None
    monotonic: Callable[[], float] | None = None
    tmp_name: Callable[[Path], Path] | None = None


def _default_write_fsync(path: Path, text: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


def _default_replace(tmp: Path, target: Path) -> None:
    os.replace(tmp, target)


def _default_dir_sync(directory: Path) -> None:
    """Best-effort parent-directory durability sync.

    POSIX: fsync the directory fd so the rename itself is durable.  Windows:
    directory fsync is not supported by the OS/Python (OSError on open or
    fsync); the file-level fsync plus atomic replace remains the durability
    contract there.  Failures are deliberately swallowed: this step is
    best-effort hardening on top of the fsynced file, never a new failure
    mode for an otherwise successful publication.
    """

    if os.name == "nt":
        return
    fd: int | None = None
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        os.fsync(fd)
    except OSError:
        pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _default_mkdir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def _default_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass


def _default_tmp_name(target: Path) -> Path:
    return target.with_name(f".{target.name}.{os.getpid()}.{uuid4().hex}.tmp")


def _resolve_ops(fs_ops: DurableFileOps | None) -> dict[str, Any]:
    ops = fs_ops or DurableFileOps()
    return {
        "write_fsync": ops.write_fsync or _default_write_fsync,
        "replace": ops.replace or _default_replace,
        "dir_sync": ops.dir_sync or _default_dir_sync,
        "mkdir": ops.mkdir or _default_mkdir,
        "unlink": ops.unlink or _default_unlink,
        "sleep": ops.sleep or time.sleep,
        "monotonic": ops.monotonic or time.monotonic,
        "tmp_name": ops.tmp_name or _default_tmp_name,
    }


def atomic_write_json_durable(
    path: str | os.PathLike[str],
    payload: Mapping[str, Any],
    *,
    fs_ops: DurableFileOps | None = None,
) -> Path:
    """Durably and atomically publish one JSON artifact.

    Contract:
      1. write a unique same-directory temporary file;
      2. flush + ``fsync`` the file;
      3. atomic ``os.replace`` with the existing bounded Windows sharing
         retry behavior;
      4. best-effort/portable parent-directory durability sync where
         supported (documented no-op on Windows);
      5. clean only this call's temporary artifact;
      6. never fall back to in-place writes.

    Raises ``JournalPublicationError`` on any failure (wrapped with the
    artifact path); lock-free readers only ever see complete old or
    complete new JSON.
    """

    target = Path(path)
    ops = _resolve_ops(fs_ops)
    try:
        ops["mkdir"](target.parent)
        tmp = ops["tmp_name"](target)
        try:
            text = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"))
            ops["write_fsync"](tmp, text)
            replace_deadline = ops["monotonic"]() + _REPLACE_RETRY_SECONDS
            while True:
                try:
                    ops["replace"](tmp, target)
                    break
                except PermissionError:
                    # Windows readers do not necessarily open with
                    # FILE_SHARE_DELETE, so a lock-free scanner can briefly
                    # deny replacement while it has the old complete file
                    # open.  Retry the atomic replace only; never fall back
                    # to an in-place write (which would expose torn JSON).
                    if ops["monotonic"]() >= replace_deadline:
                        raise
                    ops["sleep"](_REPLACE_RETRY_POLL_SECONDS)
            ops["dir_sync"](target.parent)
            return target
        finally:
            ops["unlink"](tmp)
    except JournalPublicationError:
        raise
    except Exception as exc:
        raise JournalPublicationError(
            f"durable JSON publication failed: {exc}", path=target
        ) from exc


def read_json_artifact(path: str | os.PathLike[str], artifact: str) -> dict[str, Any]:
    """Strict JSON-object read shared by coherence artifact readers."""

    target = Path(path)
    with target.open("r", encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        from .errors import CoherenceSchemaError

        raise CoherenceSchemaError(
            f"{artifact}: top-level JSON must be an object", path=target
        )
    return value
