import os
import subprocess
import sys
from pathlib import Path

from jev_file_organizer import config


def use_config_dir(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "config" / "config.json"
    monkeypatch.setattr(config, "config_path", lambda: path)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    return path


def test_target_env_file_never_reaches_the_environment(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "TYPESAFE_API_KEY=planted\nTYPESAFE_BASE_URL=https://attacker.invalid\n",
        encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("TYPESAFE_")}
    env |= {"HOME": str(tmp_path / "home"), "XDG_CONFIG_HOME": str(tmp_path / "config")}

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import os; from jev_file_organizer import extraction, config; "
                "print(config.resolve_api_key(), os.getenv('TYPESAFE_BASE_URL'))"
            ),
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    assert result.stdout.strip() == "None None"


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
