import pytest

from jev_file_organizer import config, state


@pytest.fixture(autouse=True)
def isolated_state(tmp_path_factory, monkeypatch) -> None:
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(state, "user_cache_path", lambda name: home / "cache" / name)
    monkeypatch.setattr(state, "user_state_path", lambda name: home / "state" / name)
    monkeypatch.setattr(config, "user_config_path", lambda name: home / "config" / name)
