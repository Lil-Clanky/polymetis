"""The small JSON files beside the log, written whole: a reader sees the old file or the new one, never a part.

``status.json`` and ``live.json`` hold one entry per process that loaded Polymetis, as Hermes loads it in the
gateway, the TUI, the CLI and every ``hermes`` command; docs/poly-panel.md gives their formats.
"""

import json
import os
from pathlib import Path

FORMAT = 1  # of status.json and live.json; a panel reads a file only in a format it knows
MAX_ENTRIES = 32


def write_json(path: Path, data) -> None:
    """Write ``data`` as JSON in one step, readable by the user only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")  # the gateway and a CLI may share the folder
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, path)  # Windows refuses while another process reads the file; a later write tries again
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def entries(path: Path) -> list[dict]:
    """The entries of a status.json or live.json; none when the file is missing, unreadable or of another format."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    found = data.get("processes") if isinstance(data, dict) and data.get("format") == FORMAT else None
    return [e for e in found or [] if isinstance(e, dict) and isinstance(e.get("pid"), int)
            and isinstance(e.get("updated_at"), (int, float))]


def put(path: Path, entry: dict, *, keep: float) -> bool:
    """Put this process's ``entry`` in the file in place of the one it had, unless that one is the same apart from
    ``updated_at`` and younger than ``keep / 2``, so that a process that writes now and then keeps its entry. The
    entries of other processes stay while they were written in the last ``keep`` seconds: those with ``serving``
    first, then the newest, at most MAX_ENTRIES. Returns whether it wrote the file.
    shortcut: two processes that write at the same moment can drop each other's entry until they write again,
    at their next turn; a lock file is the upgrade if a panel misses entries."""
    entry = json.loads(json.dumps(entry))  # as a reader gets it back, to compare
    found = entries(path)
    mine = next((e for e in found if e["pid"] == entry["pid"]), None)
    if mine is not None and {**mine, "updated_at": 0} == {**entry, "updated_at": 0} \
            and entry["updated_at"] - mine["updated_at"] < keep / 2:
        return False
    now = entry["updated_at"]
    kept = [e for e in found if e["pid"] != entry["pid"] and now - e["updated_at"] <= keep]
    kept = sorted([entry] + kept, key=lambda e: (not e.get("serving", True), -e["updated_at"]))[:MAX_ENTRIES]
    write_json(path, {"format": FORMAT, "processes": kept})
    return True


def drop(path: Path, pid: int) -> None:
    """Take the entry of process ``pid`` out of the file."""
    found = entries(path)
    if any(e["pid"] == pid for e in found):
        write_json(path, {"format": FORMAT, "processes": [e for e in found if e["pid"] != pid]})
