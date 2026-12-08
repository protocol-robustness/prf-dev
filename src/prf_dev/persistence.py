"""Small primitives for durable local records and advisory locks."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import tempfile
from typing import Iterator


def fsync_directory(path: str | Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path: str | Path, data: bytes, *, mode: int = 0o600,
                 create_only: bool = False, suffix: str = ".tmp") -> None:
    """Write bytes durably, replacing atomically or failing if the target exists."""
    target = Path(path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=target.name + ".", suffix=suffix, dir=target.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if create_only:
            os.link(temporary, target)
        else:
            os.replace(temporary, target)
        fsync_directory(target.parent)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def append_fsynced(path: str | Path, data: bytes, *, mode: int = 0o600,
                   create_only: bool = False) -> None:
    """Append bytes and durably flush both file contents and first creation."""
    target = Path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    if create_only:
        flags |= os.O_EXCL
    fd = os.open(target, flags, mode)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "ab") as stream:
            fd = -1
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        if fd >= 0:
            os.close(fd)
    fsync_directory(target.parent)


@contextmanager
def exclusive_lock(path: str | Path, *, blocking: bool = True,
                   mode: int = 0o600) -> Iterator[int]:
    """Hold an exclusive advisory lock on a private, non-symlink lock file."""
    fd = acquire_exclusive_lock(path, blocking=blocking, mode=mode)
    try:
        yield fd
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def acquire_exclusive_lock(path: str | Path, *, blocking: bool = True,
                           mode: int = 0o600) -> int:
    """Open and lock a descriptor; closing it releases the lock."""
    lock_path = Path(path)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, mode)
    try:
        os.fchmod(fd, mode)
        operation = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(fd, operation)
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
