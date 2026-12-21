"""Lock de instancia única a nivel sistema operativo (sin carreras).

En Windows usa `msvcrt.locking` (LockFile, bloqueo obligatorio por handle); en
POSIX `fcntl.flock`. Al ser un lock del SO, el sistema lo libera solo si el
proceso muere: no quedan locks huérfanos tras un crash.
"""

from __future__ import annotations

import os
import sys

_IS_WINDOWS = sys.platform.startswith("win")

if _IS_WINDOWS:                       # pragma: no cover - dependiente de plataforma
    import msvcrt
    _LK_NBLCK = msvcrt.LK_NBLCK
    _LK_UNLCK = msvcrt.LK_UNLCK
else:                                 # pragma: no cover - dependiente de plataforma
    import fcntl


class LockBusy(RuntimeError):
    """Otro proceso ya tiene el lock."""


class SingleInstanceLock:
    def __init__(self, path: str):
        self.path = path
        self._fd = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        d = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(d, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if _IS_WINDOWS:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, _LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            raise LockBusy(f"lock ocupado: {self.path}") from e
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            if _IS_WINDOWS:
                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, _LK_UNLCK, 1)
            else:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(self._fd)
            finally:
                self._fd = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False

    def __del__(self):                     # higiene: nunca dejar el fd abierto
        try:
            self.release()
        except Exception:
            pass
