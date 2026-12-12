import hashlib
import os
import tempfile
from pathlib import Path

from platformdirs import user_cache_path, user_state_path

from .config import APP_NAME


def cache_directory(root: Path) -> Path:
    return user_cache_path(APP_NAME) / digest(root.resolve())


def plan_directory(root: Path) -> Path:
    return user_state_path(APP_NAME) / "plans" / digest(root.resolve())


def digest(value: object) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()[:16]


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(text)
    os.replace(temporary, path)
