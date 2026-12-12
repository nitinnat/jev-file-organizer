import errno
import fcntl
import hashlib
import os
import tempfile
from pathlib import Path

from platformdirs import user_cache_path, user_state_path

from .config import APP_NAME, config_path

FULL_FSYNC = getattr(fcntl, "F_FULLFSYNC", None)
FULL_FSYNC_UNSUPPORTED = {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOTTY}


def cache_home() -> Path:
    return managed(user_cache_path(APP_NAME), "cache")


def cache_directory(root: Path) -> Path:
    return managed(user_cache_path(APP_NAME), "cache", digest(root.resolve()))


def plan_directory(root: Path) -> Path:
    return managed(user_state_path(APP_NAME), "plans", digest(root.resolve()))


def state_directories() -> set[Path]:
    return {
        path.resolve()
        for path in (user_cache_path(APP_NAME), user_state_path(APP_NAME), config_path().parent)
    }


def managed(base: Path, *parts: str) -> Path:
    for count in range(len(parts) + 1):
        if (directory := base.joinpath(*parts[:count])).is_symlink():
            raise ValueError(f"refusing symlinked JFO state directory: {directory}")
    return base.joinpath(*parts)


def digest(value: str | Path) -> str:
    return hashlib.sha256(os.fsencode(value)).hexdigest()


def private_directory(path: Path) -> None:
    for directory in reversed([d for d in (path, *path.parents) if not d.exists()]):
        directory.mkdir(mode=0o700, exist_ok=True)
        sync_directory(directory.parent)


def write_private(path: Path, text: str, exclusive: bool = False) -> None:
    private_directory(path.parent)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(text)
        stream.flush()
        sync(stream.fileno())
    if exclusive:
        try:
            os.link(temporary, path)
        finally:
            os.unlink(temporary)
    else:
        os.replace(temporary, path)
    sync_directory(path.parent)


def sync(descriptor: int) -> None:
    if FULL_FSYNC is None:
        os.fsync(descriptor)
        return
    try:
        fcntl.fcntl(descriptor, FULL_FSYNC)
    except OSError as error:
        if error.errno not in FULL_FSYNC_UNSUPPORTED:
            raise
        os.fsync(descriptor)


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        sync(descriptor)
    finally:
        os.close(descriptor)
