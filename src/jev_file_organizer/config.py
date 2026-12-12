import json
import os
import stat
import tempfile
from pathlib import Path

from platformdirs import user_config_path

APP_NAME = "jfo"


def config_path() -> Path:
    return user_config_path(APP_NAME) / "config.json"


def save_api_key(api_key: str) -> Path:
    path = config_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump({"typesafe_api_key": api_key.strip()}, file)
    os.replace(temporary, path)
    return path


def resolve_api_key() -> str | None:
    if value := os.getenv("TYPESAFE_API_KEY"):
        return value

    path = config_path()
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ValueError(f"refusing API key file {path}: {error.strerror}") from error
    with os.fdopen(descriptor, encoding="utf-8") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError(f"refusing API key file {path}: not a regular file")
        return json.load(file).get("typesafe_api_key")
