"""Cross-platform atomic file writes (with fsync) and cross-process file locking.

Uses only the Python standard library (`fcntl` on POSIX, `msvcrt` on Windows).
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Union

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None  # type: ignore[assignment]


def atomic_write_text(path: Union[str, Path], text: str) -> None:
    """Atomically write UTF-8 text to `path` via sibling temp file + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp), str(target))
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(path: Union[str, Path], data: Any, *, sort_keys: bool = False) -> None:
    """Atomically write formatted JSON to `path` with fsync durability."""
    payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=sort_keys) + "\n"
    atomic_write_text(path, payload)


def append_line_fsync(path: Union[str, Path], line: str) -> None:
    """Append a single line to `path`, flushing and fsyncing to disk."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = line if line.endswith("\n") else (line + "\n")
    with target.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: Dict[str, threading.RLock] = {}


def _get_thread_lock(lock_key: str) -> threading.RLock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[lock_key] = lock
        return lock


class CrossProcessFileLock:
    """Reentrant thread + cross-process exclusive lock backed by an OS lock file."""

    def __init__(self, lock_path: Union[str, Path], *, timeout_seconds: float = 30.0) -> None:
        self.lock_path = Path(lock_path).resolve()
        self.timeout_seconds = max(0.5, float(timeout_seconds))
        self._thread_lock = _get_thread_lock(str(self.lock_path))
        self._local = threading.local()

    def _acquire_os_lock(self) -> int:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX)
                return fd
            if _msvcrt is not None:  # pragma: no cover - Windows
                # Best-effort ensure at least 1 byte exists for byte-range locking on Windows.
                try:
                    os.lseek(fd, 0, os.SEEK_END)
                    if os.lseek(fd, 0, os.SEEK_CUR) == 0:
                        os.write(fd, b"0")
                except OSError:
                    pass
                deadline = time.monotonic() + self.timeout_seconds
                while True:
                    os.lseek(fd, 0, os.SEEK_SET)
                    try:
                        _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
                        return fd
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out acquiring cross-process lock: {self.lock_path}"
                            )
                        time.sleep(0.02)
            return fd
        except Exception:
            os.close(fd)
            raise

    def _release_os_lock(self, fd: int) -> None:
        try:
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
            elif _msvcrt is not None:  # pragma: no cover - Windows
                os.lseek(fd, 0, os.SEEK_SET)
                _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def acquire(self) -> None:
        self._thread_lock.acquire()
        depth = getattr(self._local, "depth", 0)
        if depth == 0:
            try:
                fd = self._acquire_os_lock()
            except Exception:
                self._thread_lock.release()
                raise
            self._local.fd = fd
        self._local.depth = depth + 1

    def release(self) -> None:
        depth = getattr(self._local, "depth", 0)
        if depth <= 0:
            return
        new_depth = depth - 1
        self._local.depth = new_depth
        try:
            if new_depth == 0:
                fd: Optional[int] = getattr(self._local, "fd", None)
                self._local.fd = None
                if fd is not None:
                    self._release_os_lock(fd)
        finally:
            self._thread_lock.release()

    def __enter__(self) -> CrossProcessFileLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()
