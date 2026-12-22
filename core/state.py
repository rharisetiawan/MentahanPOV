"""Idempotent post state — JSON file keyed by SHA1 of the source video path.

Each entry tracks per-platform status so reruns skip what already succeeded
and only retry the platforms that previously failed.

Several PROCESSES write this file, not just threads: the Telegram bot
(hourly insights, platform toggles, schedules, caption edits), the main.py
subprocess it spawns (mark_platform from parallel posting threads), and the
admin dashboard's /run (`docker compose run main.py`, which never sees the
bot's in-process locks). So every read-modify-write here holds two locks:

  * _LOCK, a threading.Lock, for threads inside one process, and
  * an OS file lock on `<state>.lock` next to the state file, for processes.
    POSIX uses fcntl.flock (works across containers sharing the ./state bind
    mount); Windows (dev only) uses msvcrt.locking, which has no shared
    mode, so there readers take the exclusive lock too.

Writes go to a unique mkstemp temp file in the same directory, are fsynced,
then os.replace()d over the state file, so a reader only ever sees a whole
old or a whole new file. Before each write the previous contents are kept
as `<state>.bak` (one rolling generation).

A state file that isn't valid JSON is never treated as "no history" by a
writer: that used to make the next write save a state holding one entry and
silently drop every "already posted" marker (→ double posts). Instead the
bad bytes are copied to `<state>.corrupt-<timestamp>` and StateCorruptError
is raised until someone restores the file (usually from `<state>.bak`).
Pure reads still return {} for a corrupt file, with an error logged.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt

    fcntl = None
else:
    import fcntl

    msvcrt = None

log = logging.getLogger(__name__)

_LOCK = threading.Lock()

# How long a caller waits for another process's lock before giving up.
# Critical sections are a read + JSON dump + two small writes, so anything
# near this means a stuck process, not normal contention.
LOCK_TIMEOUT_S = 30.0

# (path, mtime_ns, size) of corrupt files already reported by a read, so the
# bot's periodic jobs log the problem once instead of every tick.
_REPORTED_CORRUPT: set[tuple[str, int, int]] = set()


class StateCorruptError(RuntimeError):
    """The state file exists but can't be parsed; refusing to overwrite it."""


class StateLockTimeout(TimeoutError):
    """Another process held the state lock for longer than LOCK_TIMEOUT_S."""


def video_key(video_path: Path) -> str:
    return hashlib.sha1(str(video_path.resolve()).encode("utf-8")).hexdigest()[:12]


# --- locking ---------------------------------------------------------------


def _sibling(state_file: Path, suffix: str) -> Path:
    return state_file.with_name(state_file.name + suffix)


def _open_lock(state_file: Path, *, exclusive: bool) -> int | None:
    lock_path = _sibling(state_file, ".lock")
    if exclusive:
        # A writer that can't lock must not write: let the OSError propagate.
        state_file.parent.mkdir(parents=True, exist_ok=True)
        return os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o666)
    try:
        return os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o666)
    except OSError:
        pass
    try:
        # The dashboard mounts ./state read-only: it can't create the lock
        # file, but flock works fine on a read-only descriptor of the one
        # the bot already created.
        return os.open(lock_path, os.O_RDONLY)
    except OSError:
        # No lock file at all (or no state dir yet). Reading unlocked is
        # still safe: writers os.replace() whole files atomically.
        return None


def _try_lock(fd: int, *, exclusive: bool) -> bool:
    if fcntl is not None:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True
    # msvcrt.locking() locks bytes from the current offset; it raises
    # OSError (EACCES/EDEADLOCK) while another handle holds them.
    os.lseek(fd, 0, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def _acquire(fd: int, *, exclusive: bool) -> bool:
    deadline = time.monotonic() + LOCK_TIMEOUT_S
    delay = 0.005
    while not _try_lock(fd, exclusive=exclusive):
        if time.monotonic() >= deadline:
            return False
        time.sleep(delay)
        delay = min(delay * 2, 0.05)
    return True


@contextlib.contextmanager
def _locked(state_file: Path, *, exclusive: bool) -> Iterator[None]:
    """Hold the thread lock, then the cross-process file lock.

    The file lock alone would also separate threads (each call opens its
    own descriptor, and flock / msvcrt locks belong to the descriptor),
    but _LOCK lets threads queue on a cheap in-process lock instead of
    polling the file lock against each other.
    """
    with _LOCK:
        fd = _open_lock(state_file, exclusive=exclusive)
        held = False
        try:
            if fd is not None:
                held = _acquire(fd, exclusive=exclusive)
                if not held and exclusive:
                    raise StateLockTimeout(
                        f"{_sibling(state_file, '.lock')} still locked by another "
                        f"process after {LOCK_TIMEOUT_S:g}s; not writing"
                    )
                if not held:
                    log.warning(
                        "state lock busy for %gs; reading %s without it",
                        LOCK_TIMEOUT_S,
                        state_file,
                    )
            yield
        finally:
            if fd is not None:
                if held:
                    with contextlib.suppress(OSError):
                        _unlock(fd)
                os.close(fd)


# --- reading / writing -----------------------------------------------------


def _read_raw(state_file: Path) -> bytes | None:
    try:
        return state_file.read_bytes()
    except FileNotFoundError:
        return None


def _parse(raw: bytes) -> dict[str, Any]:
    """Raises ValueError (incl. JSON/Unicode decode errors) if unusable."""
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"top level is a {type(data).__name__}, expected an object")
    return data


def _load(state_file: Path) -> dict[str, Any]:
    """Read for display/decisions only. Corrupt → {} (never used to write)."""
    raw = _read_raw(state_file)
    if raw is None:
        return {}
    try:
        return _parse(raw)
    except ValueError as exc:
        try:
            st = state_file.stat()
            seen = (str(state_file), st.st_mtime_ns, st.st_size)
        except OSError:
            seen = (str(state_file), 0, len(raw))
        if seen not in _REPORTED_CORRUPT:
            _REPORTED_CORRUPT.add(seen)
            log.error(
                "%s is corrupt (%s); treating as empty for reading. Writes are "
                "refused until it is restored (last good copy: %s)",
                state_file,
                exc,
                _sibling(state_file, ".bak"),
            )
        return {}


def _quarantine(state_file: Path, raw: bytes) -> Path:
    """Copy the corrupt bytes aside; reuse an identical earlier copy."""
    for existing in sorted(state_file.parent.glob(state_file.name + ".corrupt-*")):
        try:
            if existing.stat().st_size == len(raw) and existing.read_bytes() == raw:
                return existing
        except OSError:
            continue
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    dest = _sibling(state_file, f".corrupt-{stamp}")
    _atomic_write(dest, raw)
    return dest


def _load_for_write(state_file: Path) -> tuple[dict[str, Any], bytes | None]:
    """(data, raw bytes as found). Caller must hold the exclusive lock."""
    raw = _read_raw(state_file)
    if raw is None:
        return {}, None
    try:
        return _parse(raw), raw
    except ValueError as exc:
        copy = _quarantine(state_file, raw)
        log.error(
            "refusing to write corrupt %s (%s); copy at %s", state_file, exc, copy
        )
        raise StateCorruptError(
            f"{state_file} is not valid JSON ({exc}). Refusing to write so the "
            f"post history isn't replaced by a near-empty state. Corrupt bytes "
            f"saved to {copy}; restore the file (e.g. from "
            f"{_sibling(state_file, '.bak')}) and retry."
        ) from exc


def _fsync_dir(directory: Path) -> None:
    # Makes the rename itself durable on POSIX. Windows can't open a
    # directory this way, and NTFS journals the rename anyway.
    if os.name != "posix":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write(path: Path, payload: bytes) -> None:
    """Unique temp file in the same dir → fsync → os.replace."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        # mkstemp creates 0600; keep the old mode so the dashboard / admin
        # (possibly another user) can still read the replaced file.
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            mode = 0o644
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _fsync_dir(path.parent)


def _save(state_file: Path, data: dict[str, Any], previous: bytes | None) -> None:
    """Persist `data`; `previous` (the bytes it was loaded from) → .bak."""
    payload = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
    if previous is not None:
        # One rolling generation: enough to undo a bad write or recover from
        # a truncated file (writers refuse to touch a corrupt one, so the
        # .bak survives until it's restored).
        _atomic_write(_sibling(state_file, ".bak"), previous)
    _atomic_write(state_file, payload)


# --- public API ------------------------------------------------------------


def load_all(state_file: Path) -> dict[str, Any]:
    """Snapshot of every entry, keyed by video key (read-only use)."""
    with _locked(state_file, exclusive=False):
        return _load(state_file)


def get(state_file: Path, video_path: Path) -> dict[str, Any]:
    with _locked(state_file, exclusive=False):
        data = _load(state_file)
    return data.get(video_key(video_path), {})


def update(state_file: Path, video_path: Path, patch: dict[str, Any]) -> dict[str, Any]:
    """Merge `patch` into the entry for this video and persist."""
    with _locked(state_file, exclusive=True):
        data, previous = _load_for_write(state_file)
        key = video_key(video_path)
        entry = data.get(key, {"video_path": str(video_path), "platforms": {}})
        entry.setdefault("platforms", {})
        for k, v in patch.items():
            if k == "platforms" and isinstance(v, dict):
                entry["platforms"].update(v)
            else:
                entry[k] = v
        entry["updated_at"] = datetime.now(timezone.utc).isoformat()
        data[key] = entry
        _save(state_file, data, previous)
        return entry


def mark_platform(
    state_file: Path,
    video_path: Path,
    platform: str,
    *,
    status: str,
    url: str | None = None,
    error: str | None = None,
    post_id: str | None = None,
) -> None:
    # post_id is the platform's own id for what was just published (YouTube
    # video id, Graph API media id, ...). The permalink alone isn't enough to
    # look a post back up later: Instagram/Threads permalinks use a shortcode,
    # not the media id the insights endpoints need (core/insights.py).
    update(
        state_file,
        video_path,
        {
            "platforms": {
                platform: {
                    "status": status,
                    "url": url,
                    "error": error,
                    "post_id": post_id,
                    "at": datetime.now(timezone.utc).isoformat(),
                }
            }
        },
    )


def already_succeeded(state_file: Path, video_path: Path, platform: str) -> bool:
    entry = get(state_file, video_path)
    return entry.get("platforms", {}).get(platform, {}).get("status") == "ok"


def video_path_for_key(state_file: Path, key: str) -> Path | None:
    """Reverse lookup: state key -> the video path it was recorded under.

    Used by telegram_bot.py's confirm/edit/cancel flow — a button's
    callback_data only has room for the short key, not a full path, so a
    tap has to look the real path back up here rather than carrying it.
    """
    with _locked(state_file, exclusive=False):
        data = _load(state_file)
    entry = data.get(key)
    if not entry or "video_path" not in entry:
        return None
    return Path(entry["video_path"])


def record_insight(
    state_file: Path,
    key: str,
    platform: str,
    window: str,
    snapshot: dict[str, Any],
) -> None:
    """Store one performance snapshot under entry[key]["insights"][platform][window].

    Done here (not through update()) because update() replaces a nested
    dict wholesale, which would drop the other platforms' / windows'
    snapshots already recorded for the same video.
    """
    with _locked(state_file, exclusive=True):
        data, previous = _load_for_write(state_file)
        entry = data.get(key)
        if entry is None:
            return
        slot = entry.setdefault("insights", {}).setdefault(platform, {})
        slot[window] = snapshot
        # Deliberately not touching updated_at: collecting stats a day after
        # posting isn't "activity" and must not reset the cleanup retention
        # clock (core/cleanup.py measures age from updated_at).
        _save(state_file, data, previous)


def scheduled_entries(state_file: Path) -> list[tuple[str, dict[str, Any]]]:
    """(key, entry) for every video with a pending scheduled post, soonest first."""
    with _locked(state_file, exclusive=False):
        data = _load(state_file)
    rows = [(k, e) for k, e in data.items() if e.get("scheduled_at")]
    rows.sort(key=lambda row: row[1]["scheduled_at"])
    return rows
