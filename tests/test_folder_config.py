import subprocess
from pathlib import Path

import pytest

from jev_file_organizer.folder_config import initialize_configs, load_guidance, read_folder_config


def test_guidance_inherits_context_and_rules_but_keeps_candidates_local(
    tmp_path: Path,
) -> None:
    child = tmp_path / "Inbox"
    child.mkdir()
    (tmp_path / ".jfo.toml").write_text(
        'context = "Household records"\nrules = ["Keep tax files separate"]\n'
        '[discovery]\ncandidate_names = ["Finance"]\n',
        encoding="utf-8",
    )
    (child / ".jfo.toml").write_text(
        'context = "Incoming documents"\nrules = ["Travel bookings stay together"]\n'
        '[discovery]\ncandidate_names = ["Travel"]\n',
        encoding="utf-8",
    )

    guidance = load_guidance(tmp_path, child)

    assert guidance.context == ("Household records", "Incoming documents")
    assert guidance.rules == (
        "Keep tax files separate",
        "Travel bookings stay together",
    )
    assert guidance.candidate_names == ("Travel",)


def test_recursive_initializer_preserves_existing_configs(tmp_path: Path) -> None:
    child = tmp_path / "Child"
    child.mkdir()
    existing = tmp_path / ".jfo.toml"
    existing.write_text('description = "Existing"\n', encoding="utf-8")

    created = initialize_configs(tmp_path, recursive=True)

    assert created == [child / ".jfo.toml"]
    assert "Existing" in existing.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('rules = "Keep taxes apart"\n', "rules must be a list of strings"),
        ('[privacy]\nexclude = "private/*"\n', "exclude must be a list of strings"),
        ('[privacy]\nredact = ["ok", 3]\n', "redact must be a list of strings"),
        ('[discovery]\ncandidate_names = "Taxes"\n', "candidate_names must be a list of strings"),
        ("rules = [\n", ".jfo.toml"),
        ('privacy = "x"\n', r"\[privacy\] must be a table"),
        ('discovery = "x"\n', r"\[discovery\] must be a table"),
        ('context = ["foo"]\n', "context must be a string"),
        ("description = 5\n", "description must be a string"),
        ('[privacy]\nredact = ["a{9999999999999999999999}"]\n', "redaction pattern"),
        ('[privacy]\nredact = ["("]\n', "redaction pattern"),
    ],
)
def test_invalid_config_raises_value_error_naming_the_file(
    tmp_path: Path, body: str, message: str
) -> None:
    (tmp_path / ".jfo.toml").write_text(body, encoding="utf-8")

    with pytest.raises(ValueError, match=message) as error:
        read_folder_config(tmp_path)

    assert str(tmp_path / ".jfo.toml") in str(error.value)


def test_recursive_initializer_skips_ignored_and_hidden_folders(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name in (".venv/lib", ".jfo/plans", "__pycache__", ".hidden", "Docs/Inner"):
        (tmp_path / name).mkdir(parents=True)

    created = initialize_configs(tmp_path, recursive=True)

    assert sorted(path.relative_to(tmp_path).as_posix() for path in created) == [
        ".jfo.toml",
        "Docs/.jfo.toml",
        "Docs/Inner/.jfo.toml",
    ]


def test_invalid_utf8_config_names_the_file(tmp_path: Path) -> None:
    (tmp_path / ".jfo.toml").write_bytes(b'description = "\xff"\n')

    with pytest.raises(ValueError, match=".jfo.toml"):
        read_folder_config(tmp_path)
