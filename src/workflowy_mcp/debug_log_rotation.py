"""Explicit-path compatibility append/reset utilities; no fixed daemon targets.

U07 retires both global destinations and their fixed-daemon in-run rotation.
Source-stem DEBUG traces use plain append. Explicit legacy utility callers may
still select the old names and get the existing 10-MiB/five-generation behavior;
this module never chooses a destination or creates one on import. U02 owns the
separate removal of the old server import-time caller. U08 owns startup cleanup
of legacy files, not a new runtime collector or retention knob here.
"""

import os
import threading

# No fixed daemon writer is registered. The explicit-path compatibility
# predicate below retains the historical utility contract for outside callers.
DAEMON_LOG_NAMES = frozenset()
DAEMON_LOG_DIR_NAME = "logs"

ROTATION_MAX_BYTES = 10 * 1024 * 1024
ROTATION_GENERATIONS = 5

_ROTATION_LOCK = threading.Lock()


def is_daemon_debug_log(path) -> bool:
    """Recognize an explicitly supplied historical compatibility target only."""
    text = os.fspath(path)
    name = os.path.basename(text).lower()
    if name not in {"reconcile_debug.log", "etch_debug.log"}:
        return False
    parent = os.path.basename(os.path.dirname(os.path.abspath(text)))
    return parent.lower() == DAEMON_LOG_DIR_NAME


def _rotate(path: str, *, generations: int) -> None:
    """Shift the generations by one rename each, dropping the oldest."""
    oldest = f"{path}.{generations}"
    if os.path.exists(oldest):
        os.remove(oldest)
    for index in range(generations - 1, 0, -1):
        source = f"{path}.{index}"
        if not os.path.exists(source):
            continue
        target = f"{path}.{index + 1}"
        if os.path.exists(target):
            os.remove(target)
        os.rename(source, target)
    first = f"{path}.1"
    if os.path.exists(first):
        os.remove(first)
    os.rename(path, first)


def _rotate_if_due(path: str, incoming: int, max_bytes: int, generations: int) -> bool:
    """Rotate `path` when this append would cross the byte budget."""
    try:
        current = os.path.getsize(path)
    except OSError:
        # No file yet (or unreadable size): the append creates it.
        return False
    if current == 0 or current + incoming <= max_bytes:
        return False
    _rotate(path, generations=generations)
    return True


def _append_unlocked(path: str, payload: str) -> None:
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(payload)


# @beacon[
#   id=auto-beacon@append_debug_line-rb,
#   role=append_debug_line,
#   slice_labels=ra-logging,ra-reconcile,
#   kind=ast,
#   comment=Explicit-path compatibility append utility; no fixed daemon targets remain registered and source-stem DEBUG traces append unchanged without rotation. Only outside callers explicitly selecting a historical logs name retain the old rename rotation under the shared lock.,
# ]
def append_debug_line(path, line: str, *, max_bytes: int | None = None,
                      generations: int | None = None) -> None:
    """Append one explicit debug line; retain historical utility compatibility.

    Args:
        path: destination log path (str or os.PathLike)
        line: the complete line; a trailing newline is added when missing
        max_bytes: rotation budget override (tests inject a small one)
        generations: generation count override (tests inject a small one)

    An explicit historical compatibility path uses the module lock, so the size check,
    the rotation and the append cannot interleave with another writer. Any
    other path keeps the plain append. Filesystem errors are raised to the
    caller, which owns its best-effort policy.
    """
    text = os.fspath(path)
    payload = line if line.endswith("\n") else line + "\n"
    if not is_daemon_debug_log(text):
        _append_unlocked(text, payload)
        return
    budget = ROTATION_MAX_BYTES if max_bytes is None else max_bytes
    count = ROTATION_GENERATIONS if generations is None else generations
    with _ROTATION_LOCK:
        _rotate_if_due(text, len(payload.encode("utf-8")), budget, count)
        _append_unlocked(text, payload)


def reset_debug_log(path) -> None:
    """Empty one debug log in place, preserving the numbered generations.

    Explicit utility callers retain truncate-before-first-log semantics; the
    U07 boundary calls this only for a DEBUG trace. Backups are left alone.
    Historical compatibility paths truncate under the rotation lock so a
    concurrent writer cannot rotate the emptied file mid-reset.
    """
    text = os.fspath(path)
    if not is_daemon_debug_log(text):
        with open(text, "w", encoding="utf-8"):
            pass
        return
    with _ROTATION_LOCK:
        with open(text, "w", encoding="utf-8"):
            pass
