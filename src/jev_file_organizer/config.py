import json
import os
from pathlib import Path

from platformdirs import user_config_path

APP_NAME = "jfo"


def config_path() -> Path:
    return user_config_path(APP_NAME) / "config.json"


def save_api_key(api_key: str) -> Path:
    path = config_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
        os.fchmod(file.fileno(), 0o600)
        json.dump({"typesafe_api_key": api_key.strip()}, file)
    return path


def resolve_api_key() -> str | None:
    if value := os.getenv("TYPESAFE_API_KEY"):
        return value

    path = config_path()
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8")).get("typesafe_api_key")
