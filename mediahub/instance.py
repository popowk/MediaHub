"""Cross-platform advisory lock for the managed service and offline updates."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path


@contextmanager
def instance_lock(directory: Path):
    directory.mkdir(parents=True,exist_ok=True)
    path=directory/"instance.lock"
    if path.is_symlink():
        raise ValueError("instance lock must not be a symlink")
    with path.open("a+b") as f:
        if f.seek(0,os.SEEK_END)==0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        try:
            if os.name=="nt":
                import msvcrt
                msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("MediaHub is running or another maintenance process holds the lock") from exc
        try:
            yield
        finally:
            f.seek(0)
            if os.name=="nt":
                msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
            else:
                fcntl.flock(f.fileno(),fcntl.LOCK_UN)
