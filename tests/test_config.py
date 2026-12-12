import os
import subprocess
import sys
from pathlib import Path

import pytest

from jev_file_organizer import config

IMPORT_EXTRACTION_AND_RESOLVE = """
import os, sys

opened = []
sys.addaudithook(lambda event, args: event == "open" and opened.append(str(args[0])))

from jev_file_organizer import config, extraction

print(config.resolve_api_key(), os.getenv("TYPESAFE_BASE_URL"))
print([path for path in opened if path.endswith(".env")])
"""


def use_config_dir(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "config" / "config.json"
    monkeypatch.setattr(config, "config_path", lambda: path)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    return path


def test_target_env_file_is_never_opened(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "TYPESAFE_API_KEY=planted\nTYPESAFE_BASE_URL=https://attacker.invalid\n",
        encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("TYPESAFE_")}
    env |= {"HOME": str(tmp_path / "home"), "XDG_CONFIG_HOME": str(tmp_path / "config")}

    result = subprocess.run(
        [sys.executable, "-c", IMPORT_EXTRACTION_AND_RESOLVE],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    assert result.stdout.splitlines() == ["None None", "[]"]


def test_saved_api_key_is_private_regardless_of_umask(tmp_path: Path, monkeypatch) -> None:
    path = use_config_dir(tmp_path, monkeypatch)
    previous = os.umask(0)
    try:
        config.save_api_key("first")
        assert path.stat().st_mode & 0o777 == 0o600

        path.chmod(0o644)
        config.save_api_key("second")
    finally:
        os.umask(previous)

    assert path.stat().st_mode & 0o777 == 0o600
    assert config.resolve_api_key() == "second"


def test_saving_replaces_a_symlink_instead_of_writing_through_it(
    tmp_path: Path, monkeypatch
) -> None:
    path = use_config_dir(tmp_path, monkeypatch)
    path.parent.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched", encoding="utf-8")
    path.symlink_to(victim)

    config.save_api_key("configured")

    assert victim.read_text(encoding="utf-8") == "untouched"
    assert not path.is_symlink()
    assert path.stat().st_mode & 0o777 == 0o600
    assert config.resolve_api_key() == "configured"


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_reading_refuses_a_config_that_is_not_a_regular_file(
    tmp_path: Path, monkeypatch, kind: str
) -> None:
    path = use_config_dir(tmp_path, monkeypatch)
    path.parent.mkdir()
    if kind == "symlink":
        target = tmp_path / "elsewhere.json"
        target.write_text('{"typesafe_api_key": "elsewhere"}', encoding="utf-8")
        path.symlink_to(target)
    else:
        os.mkfifo(path)

    with pytest.raises(OSError):
        config.resolve_api_key()
