import json
import signal
import time
from pathlib import Path
from types import SimpleNamespace

import click
import pytest
from typer.testing import CliRunner

from jev_file_organizer.cache import cache_paths
from jev_file_organizer.classifier import JevClassifier
from jev_file_organizer.cli import app
from jev_file_organizer.extraction import TextExtractor
from jev_file_organizer.folder_config import FolderGuidance, load_privacy_policy
from jev_file_organizer.models import FileEvidence, FolderOption
from jev_file_organizer.privacy import PrivacyError, PrivacyPolicy

runner = CliRunner()


def test_policy_excludes_credentials_and_configured_paths(tmp_path: Path) -> None:
    (tmp_path / ".jfo.toml").write_text('[privacy]\nexclude = ["private/**"]\n', encoding="utf-8")
    policy = load_privacy_policy(tmp_path)

    assert policy.excludes(tmp_path, tmp_path / ".env")
    assert policy.excludes(tmp_path, tmp_path / "private" / "notes.txt")
    assert not policy.excludes(tmp_path, tmp_path / "notes.txt")


def test_redaction_happens_before_cache_write(tmp_path: Path) -> None:
    source = tmp_path / "notes.txt"
    source.write_text("token=secret-123", encoding="utf-8")
    extractor = TextExtractor(tmp_path, privacy=PrivacyPolicy(redact_patterns=(r"secret-\d+",)))

    assert extractor.extract(source).content == "token=[REDACTED]"
    extractor.flush()

    raw_cache = cache_paths(tmp_path)[0].read_text(encoding="utf-8")
    assert "secret-123" not in raw_cache
    assert "[REDACTED]" in raw_cache


class CaptureClient:
    def __init__(self) -> None:
        self.state = None

    def system_one(self, state, questions):
        self.state = state
        return SimpleNamespace(
            nouls={key: SimpleNamespace(noul=0.8) for key in questions},
            request_id="privacy-test",
        )


def test_classifier_redacts_every_outbound_string(tmp_path: Path) -> None:
    client = CaptureClient()
    classifier = JevClassifier(
        "test-key", "jev-test", PrivacyPolicy(redact_patterns=(r"secret-\d+",))
    )
    classifier._client = client

    classifier.classify(
        tmp_path,
        [FileEvidence(tmp_path / "secret-123.txt", "token secret-123", "markitdown")],
        [FolderOption(tmp_path / "secret-123")],
        0.7,
        FolderGuidance(context=("secret-123",), rules=("hide secret-123",)),
    )

    assert "secret-123" not in json.dumps(client.state)
    assert "[REDACTED]" in json.dumps(client.state)


def test_payload_preview_and_cache_commands(tmp_path: Path) -> None:
    (tmp_path / "Finance").mkdir()
    (tmp_path / "notes.txt").write_text("account secret-123", encoding="utf-8")
    (tmp_path / ".env").write_text("TYPESAFE_API_KEY=", encoding="utf-8")
    (tmp_path / ".jfo.toml").write_text('[privacy]\nredact = ["secret-[0-9]+"]\n', encoding="utf-8")

    preview = runner.invoke(app, ["payloads", str(tmp_path), "--include-hidden"])

    assert preview.exit_code == 0
    assert "secret-123" not in preview.stdout
    assert "[REDACTED]" in preview.stdout
    assert '".env"' in preview.stdout
    assert "No Jev request was made" in preview.stderr
    assert json.loads(preview.stdout)["excluded"] == [".env"]

    inspection = runner.invoke(app, ["cache", "inspect", str(tmp_path)])
    assert inspection.exit_code == 0
    assert "1 cache file(s)" in click.unstyle(inspection.stdout)

    cleared = runner.invoke(app, ["cache", "clear", str(tmp_path)])
    assert cleared.exit_code == 0
    assert cache_paths(tmp_path) == []


def write_config(folder: Path, body: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".jfo.toml").write_text(body, encoding="utf-8")


def test_documented_globstar_patterns_exclude_every_depth(tmp_path: Path) -> None:
    write_config(tmp_path, '[privacy]\nexclude = ["private/**", "**/secrets/**"]\n')
    policy = load_privacy_policy(tmp_path)

    assert policy.excludes(tmp_path, tmp_path / "private")
    assert policy.excludes(tmp_path, tmp_path / "private" / "deep" / "x.txt")
    assert policy.excludes(tmp_path, tmp_path / "secrets" / "x.txt")
    assert policy.excludes(tmp_path, tmp_path / "Work" / "secrets" / "a" / "b.txt")
    assert policy.excludes(tmp_path, tmp_path / "Work" / "private" / "x.txt")


def test_patterns_match_at_any_depth_unless_led_by_slash(tmp_path: Path) -> None:
    write_config(tmp_path, '[privacy]\nexclude = ["private/*", "./secret.txt", "/root-only/*"]\n')
    policy = load_privacy_policy(tmp_path)

    assert policy.excludes(tmp_path, tmp_path / "private" / "deep" / "x.txt")
    assert policy.excludes(tmp_path, tmp_path / "Work" / "private" / "x.txt")
    assert policy.excludes(tmp_path, tmp_path / "Work" / "secret.txt")
    assert policy.excludes(tmp_path, tmp_path / "root-only" / "x.txt")
    assert not policy.excludes(tmp_path, tmp_path / "Work" / "root-only" / "x.txt")
    assert not policy.excludes(tmp_path, tmp_path / "Work" / "private")


def test_default_credential_excludes_ignore_case(tmp_path: Path) -> None:
    policy = PrivacyPolicy()

    for name in ("ID_RSA", "server.PEM", ".ENV", "Keys/.Env.Local"):
        assert policy.excludes(tmp_path, tmp_path / name)
    assert not policy.excludes(tmp_path, tmp_path / "environment.txt")


def test_nested_privacy_excludes_are_anchored_and_redactions_apply_everywhere(
    tmp_path: Path,
) -> None:
    write_config(tmp_path, '[privacy]\nredact = ["root-[0-9]+"]\n')
    write_config(
        tmp_path / "Work",
        '[privacy]\nexclude = ["private/*", "secrets", "/top"]\nredact = ["work-[0-9]+"]\n',
    )
    policy = load_privacy_policy(tmp_path)

    assert policy.excludes(tmp_path, tmp_path / "Work" / "private" / "x.txt")
    assert policy.excludes(tmp_path, tmp_path / "Work" / "a" / "secrets" / "x.txt")
    assert policy.excludes(tmp_path, tmp_path / "Work" / "top" / "x.txt")
    assert not policy.excludes(tmp_path, tmp_path / "Work" / "a" / "top" / "x.txt")
    assert not policy.excludes(tmp_path, tmp_path / "private" / "x.txt")
    assert not policy.excludes(tmp_path, tmp_path / "Home" / "secrets" / "x.txt")
    assert policy.redact("root-1 work-2") == "[REDACTED] [REDACTED]"
    assert policy.cache_key != PrivacyPolicy(redact_patterns=("root-[0-9]+",)).cache_key


def test_catastrophic_redaction_pattern_fails_closed_quickly() -> None:
    policy = PrivacyPolicy(redact_patterns=("(a+)+$",))
    handler = signal.getsignal(signal.SIGALRM)
    started = time.monotonic()

    with pytest.raises(PrivacyError, match=r"\(a\+\)\+\$"):
        policy.redact("a" * 30 + "!")

    assert time.monotonic() - started < 2
    assert signal.getsignal(signal.SIGALRM) is handler
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_redaction_timeout_is_a_clean_cli_error(tmp_path: Path) -> None:
    (tmp_path / "Finance").mkdir()
    (tmp_path / "notes.txt").write_text("a" * 30 + "!", encoding="utf-8")
    write_config(tmp_path, '[privacy]\nredact = ["(a+)+$"]\n')

    result = runner.invoke(app, ["payloads", str(tmp_path)])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Privacy policy error" in result.output
    assert "a" * 30 not in result.output


def test_character_classes_and_dot_segments_exclude(tmp_path: Path) -> None:
    policy = PrivacyPolicy(
        exclude_patterns=("*.[ch]", "report[0-9].pdf", "[!a]*.key", "./private/**", "./x")
    )

    for name in ("src/a.c", "lib/b.H", "report1.pdf", "b.key", "Work/private/b.txt", "Work/x"):
        assert policy.excludes(tmp_path, tmp_path / name)
    for name in ("a.cpp", "reportA.pdf", "a.key", "Work/xy"):
        assert not policy.excludes(tmp_path, tmp_path / name)


def test_matching_normalizes_unicode(tmp_path: Path) -> None:
    policy = PrivacyPolicy(
        exclude_patterns=("résumé.pdf", "STRASSE", "Stra?e.txt", "[ß].txt", "[!x]?.md")
    )

    for name in ("re\u0301sume\u0301.pdf", "straße/x.txt", "Straße.txt", "ß.txt", "ßa.md"):
        assert policy.excludes(tmp_path, tmp_path / name)
    assert not PrivacyPolicy(exclude_patterns=("[!ß].txt",)).excludes(tmp_path, tmp_path / "ß.txt")


def test_declaring_folder_name_is_literal(tmp_path: Path) -> None:
    write_config(tmp_path / "Docs" / "*", '[privacy]\nexclude = ["**"]\n')
    policy = load_privacy_policy(tmp_path)

    assert policy.excludes(tmp_path, tmp_path / "Docs" / "*" / "x.txt")
    assert not policy.excludes(tmp_path, tmp_path / "Docs" / "a.txt")


def test_excluded_folders_are_not_offered_in_payloads(tmp_path: Path) -> None:
    (tmp_path / "private").mkdir()
    (tmp_path / "Finance").mkdir()
    (tmp_path / "notes.txt").write_text("notes", encoding="utf-8")
    write_config(tmp_path, '[privacy]\nexclude = ["private"]\n')

    result = runner.invoke(app, ["payloads", str(tmp_path)])

    assert result.exit_code == 0
    folders = json.loads(click.unstyle(result.stdout).split("No Jev request")[0])["payloads"][0]
    assert [folder["name"] for folder in folders["available_folders"]] == ["Finance"]


@pytest.mark.parametrize("command", ["payloads", "candidates"])
def test_invalid_child_config_is_a_clean_cli_error(tmp_path: Path, command: str) -> None:
    write_config(tmp_path / "Work", 'rules = "Keep taxes apart"\n')

    result = runner.invoke(app, [command, str(tmp_path)])

    assert result.exit_code != 0
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "rules must be a list of strings" in " ".join(
        click.unstyle(result.output).replace("│", "").split()
    )


def test_excluded_subtree_configs_are_not_read(tmp_path: Path) -> None:
    (tmp_path / "Finance").mkdir()
    (tmp_path / "notes.txt").write_text("note", encoding="utf-8")
    write_config(tmp_path, '[privacy]\nexclude = ["private/**"]\n')
    write_config(tmp_path / "Work" / "private", "rules = [\n")
    (tmp_path / "Work" / "private" / "x.txt").write_text("hidden", encoding="utf-8")

    result = runner.invoke(app, ["payloads", str(tmp_path)])

    assert result.exit_code == 0
    assert "Work/private/x.txt" in result.stdout


def test_redactions_come_only_from_eligible_configs(tmp_path: Path) -> None:
    write_config(tmp_path, '[privacy]\nexclude = ["private"]\n')
    write_config(tmp_path / "private", '[privacy]\nredact = ["note"]\n')

    assert load_privacy_policy(tmp_path).redact("note") == "note"


def test_redaction_timeout_discards_staged_cache_entries(tmp_path: Path) -> None:
    (tmp_path / "Finance").mkdir()
    (tmp_path / "a.txt").write_text("safe", encoding="utf-8")
    (tmp_path / "b.txt").write_text("a" * 30 + "!", encoding="utf-8")
    write_config(tmp_path, '[privacy]\nredact = ["(a+)+$"]\n')

    result = runner.invoke(app, ["payloads", str(tmp_path)])

    assert result.exit_code == 1
    assert cache_paths(tmp_path) == []


def test_redaction_refuses_to_replace_an_active_timer() -> None:
    signal.setitimer(signal.ITIMER_REAL, 30)
    try:
        with pytest.raises(PrivacyError, match="timer"):
            PrivacyPolicy(redact_patterns=("x",)).redact("x")
        assert signal.getitimer(signal.ITIMER_REAL)[0] > 0
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def test_candidates_omit_excluded_names(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("note", encoding="utf-8")
    write_config(
        tmp_path,
        '[discovery]\ncandidate_names = ["Private", "Travel"]\n[privacy]\nexclude = ["private"]\n',
    )

    result = runner.invoke(app, ["candidates", str(tmp_path)])

    assert result.exit_code == 0
    assert "Travel" in result.stdout
    assert "Private" not in result.stdout


def cached_text(root: Path) -> str:
    return "".join(path.read_text(encoding="utf-8") for path in cache_paths(root))


def test_newly_excluded_files_and_folders_leave_the_cache(tmp_path: Path) -> None:
    (tmp_path / "Finance").mkdir()
    (tmp_path / "keep.txt").write_text("keep-text", encoding="utf-8")
    (tmp_path / "drop.txt").write_text("drop-text", encoding="utf-8")
    (tmp_path / "Work" / "private").mkdir(parents=True)
    (tmp_path / "Work" / "notes.txt").write_text("work-text", encoding="utf-8")
    (tmp_path / "Work" / "private" / "x.txt").write_text("private-text", encoding="utf-8")
    assert runner.invoke(app, ["payloads", str(tmp_path)]).exit_code == 0
    assert "drop-text" in cached_text(tmp_path)
    assert "private-text" in cached_text(tmp_path)

    write_config(tmp_path, '[privacy]\nexclude = ["drop.txt", "private"]\n')
    assert runner.invoke(app, ["payloads", str(tmp_path)]).exit_code == 0

    cached = cached_text(tmp_path)
    assert "keep-text" in cached
    assert "work-text" in cached
    assert "drop-text" not in cached
    assert "private-text" not in cached
