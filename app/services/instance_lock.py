from __future__ import annotations

import os
from pathlib import Path
import sys
import time


class InterProcessLock:
    """OS-enforced non-blocking file lock that auto-releases on process crash/exit."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = Path(lock_path)
        self._handle = None
        self._acquired = False

    @property
    def is_acquired(self) -> bool:
        return self._acquired

    def _try_lock_once(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.lock_path, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    handle.close()
                    return False
            else:
                import fcntl

                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    handle.close()
                    return False

            try:
                handle.seek(0)
                handle.truncate(0)
                handle.write(f"{os.getpid()}\n".encode("ascii"))
                handle.flush()
            except OSError:
                pass
            self._handle = handle
            self._acquired = True
            return True
        except Exception:
            try:
                handle.close()
            except OSError:
                pass
            raise

    def acquire(self, *, timeout_seconds: float = 0.0, poll_interval: float = 0.1) -> bool:
        if self._acquired:
            return True
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        while True:
            if self._try_lock_once():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(max(0.02, min(poll_interval, max(0.02, deadline - time.monotonic()))))

    def release(self) -> None:
        handle = self._handle
        self._handle = None
        was_acquired = self._acquired
        self._acquired = False
        if handle is None:
            return
        try:
            if was_acquired:
                if sys.platform == "win32":
                    import msvcrt

                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl

                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            try:
                handle.close()
            except OSError:
                pass

    def __enter__(self) -> InterProcessLock:
        if not self.acquire():
            raise RuntimeError(f"Could not acquire lock: {self.lock_path}")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
