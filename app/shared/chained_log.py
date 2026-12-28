"""Logs whose entries are tied together: every entry carries the fingerprint of the one before it, so an entry that was
changed, added in between or taken out shows as a break. The decision log of each node and the central log of the model
calls are written here.

A write reads the end of the file only. It takes the same time for a log of ten entries and of a million, and a question
writes several entries, so this decides how long a question waits.

A process that stops in the middle of a write leaves half a line. The next write moves that rest into
``<log>.unfinished`` and says so in an entry of its own. The log goes on, and what happened stays visible.
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

Entry = dict[str, Any]
# (the new event, the entry before it or None) -> the entry as it is written, with its fingerprint
Tie = Callable[[Entry, "Entry | None"], Entry]

SET_ASIDE = ".unfinished"
BROKEN = "Refusing to append to an invalid audit chain"
_BLOCK = 8192
_left: dict[Path, tuple[int, int]] = {}  # the size and the time of each log after the last write of this process


def append(path: Path, event: Entry, tie: Tie, unfinished: Entry, verify: Callable[[Path], bool] | None = None) -> Entry:
    """Write one event after the last entry and return the entry.

    ``unfinished`` is the event that is written first when the log ends in half a line. ``verify`` checks the whole
    chain. It is asked only when the file is not as this process left it: at the first write, and after somebody else
    wrote to the file or changed it. A log that fails it is not continued."""
    path = path.absolute()
    with file_lock(path):
        previous, rest, start = _end_of(path)
        if rest:
            _set_aside(path, rest, start)
        if verify is not None and _left.get(path) != _state(path) and not verify(path):
            raise ValueError(BROKEN)
        lines = b""
        if rest:
            previous = tie({**unfinished, "characters": len(rest)}, previous)
            lines = _line(previous)
        entry = tie(event, previous)
        with path.open("ab") as stream:
            stream.write(lines + _line(entry))
        _left[path] = _state(path)
    return entry


def entries_from_the_end(path: Path) -> Iterator[Entry]:
    """The entries of a log, the latest first, read from the end block by block. A line that is no entry is passed over:
    a node may be writing it at this moment."""
    try:
        with path.open("rb") as stream:
            at = stream.seek(0, os.SEEK_END)
            rest = b""
            while at > 0:
                size = min(_BLOCK * 8, at)
                at -= size
                stream.seek(at)
                lines = (stream.read(size) + rest).split(b"\n")
                rest = lines.pop(0)  # its beginning may stand in the block before
                yield from filter(None, map(_read, reversed(lines)))
            found = _read(rest)
            if found:
                yield found
    except OSError:
        return


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """One writer at a time, between threads and between processes, through a lock file beside ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_mode = "r+b" if lock_path.exists() else "w+b"
    with lock_path.open(lock_mode) as lock_file:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0)
            if lock_file.read(1) == b"":
                lock_file.seek(0)
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _line(entry: Entry) -> bytes:
    return json.dumps(entry, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"


def _read(line: bytes) -> Entry | None:
    try:
        found = json.loads(line) if line.strip() else None
    except (ValueError, RecursionError):
        return None
    return found if isinstance(found, dict) else None


def _state(path: Path) -> tuple[int, int]:
    try:
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns
    except FileNotFoundError:
        return 0, 0


def _last_line(path: Path, end: int) -> tuple[bytes, int]:
    """The last line before ``end`` and the place where it starts."""
    with path.open("rb") as stream:
        size = _BLOCK
        while True:
            start = max(0, end - size)
            stream.seek(start)
            data = stream.read(end - start)
            cut = data[:-1].rfind(b"\n")
            if cut >= 0 or start == 0:
                return data[cut + 1:], start + cut + 1
            size *= 4


def _end_of(path: Path) -> tuple[Entry | None, bytes, int]:
    """(the last whole entry, the half line after it or nothing, the place where that rest starts)."""
    size = _state(path)[0]
    if not size:
        return None, b"", 0
    line, start = _last_line(path, size)
    if line.endswith(b"\n"):  # it was written to its end, so a line that is no entry was changed by somebody
        entry = _read(line)
        if entry is None:
            raise ValueError(BROKEN)
        return entry, b"", size
    before = _read(_last_line(path, start)[0]) if start else None
    if start and before is None:  # more than the last line is damaged: that is no write that broke off
        raise ValueError(BROKEN)
    return before, line, start


def _set_aside(path: Path, rest: bytes, start: int) -> None:
    note = {"set_aside_at": datetime.now(timezone.utc).isoformat(), "text": rest.decode("utf-8", errors="replace")}
    with path.with_name(path.name + SET_ASIDE).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(note, ensure_ascii=False) + "\n")
    with path.open("r+b") as stream:
        stream.truncate(start)
