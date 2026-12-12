import json
import os
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jev_file_organizer import state
from jev_file_organizer.cache import cache_paths, clear_caches
from jev_file_organizer.cli import app
from jev_file_organizer.discovery import DiscoveryCorpus
from jev_file_organizer.extraction import TextExtractor, limit_pages
from jev_file_organizer.folder_config import FolderGuidance
from jev_file_organizer.models import Decision, DecisionStatus, FileEvidence, FolderOption
from jev_file_organizer.organizer import create_intelligent_plan
from jev_file_organizer.plans import PlanStore
from jev_file_organizer.privacy import DEFAULT_EXCLUDES, PrivacyPolicy


def test_cache_reuses_unchanged_extraction_and_invalidates_changes(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("initial notes", encoding="utf-8")
    first_extractor = TextExtractor(tmp_path)

    first = first_extractor.extract(path)
    first_extractor.flush()
    second_extractor = TextExtractor(tmp_path)
    cached = second_extractor.extract(path)

    assert first.extraction == "markitdown"
    assert cached.extraction == "cache:markitdown"
    assert second_extractor.cache.hits == 1

    path.write_text("changed notes with a different size", encoding="utf-8")
    refreshed = second_extractor.extract(path)

    assert refreshed.extraction == "markitdown"
    assert second_extractor.cache.misses == 1


def test_cache_rebuilds_when_json_has_the_wrong_shape(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("release notes", encoding="utf-8")
    first = TextExtractor(tmp_path)
    first.extract(path)
    first.flush()
    cache_paths(tmp_path)[0].write_text("[]", encoding="utf-8")

    extractor = TextExtractor(tmp_path)
    evidence = extractor.extract(path)
    extractor.flush()

    assert evidence.content == "release notes"
    assert evidence.extraction == "markitdown"


def test_cache_rebuilds_malformed_file_entry(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("release notes", encoding="utf-8")
    extractor = TextExtractor(tmp_path)
    extractor.extract(path)
    extractor.flush()
    extractor = TextExtractor(tmp_path)
    cache_paths(tmp_path)[0].write_text(
        json.dumps(
            {
                "version": 2,
                "entries": {
                    path.name: {"fingerprint": extractor.cache.fingerprint(path)},
                },
            }
        ),
        encoding="utf-8",
    )

    evidence = extractor.extract(path)

    assert evidence.content == "release notes"
    assert evidence.extraction == "markitdown"


def test_page_limit_uses_form_feed_boundaries() -> None:
    assert limit_pages("one\ftwo\fthree", 2) == "one\n\ntwo"


class VaryingClassifier:
    cache_namespace = "test:classification-v1"

    def __init__(self) -> None:
        self.calls = 0
        self.seen: list[str] = []

    def discover(
        self,
        parent: Path,
        evidence: list[FileEvidence],
        corpus: DiscoveryCorpus,
        guidance: FolderGuidance,
        threshold: float,
        min_files: int,
    ) -> list:
        return []

    def classify(
        self,
        parent: Path,
        evidence: list[FileEvidence],
        destinations: list[FolderOption],
        threshold: float,
        guidance: FolderGuidance,
    ) -> list[Decision]:
        self.calls += 1
        self.seen.extend(item.content for item in evidence)
        confidence = 0.71 if self.calls == 1 else 0.69
        return [
            Decision(
                source=item.path,
                destination=destinations[0].path / item.path.name,
                choice="folder_0",
                confidence=confidence,
                status=(
                    DecisionStatus.MOVE
                    if confidence >= threshold
                    else DecisionStatus.LOW_CONFIDENCE
                ),
                extraction=item.extraction,
                probabilities={"folder_0": confidence},
                request_id=f"request-{self.calls}",
            )
            for item in evidence
        ]


def test_classification_cache_stabilizes_unchanged_decisions(tmp_path: Path) -> None:
    (tmp_path / "Finance").mkdir()
    source = tmp_path / "invoice.txt"
    source.write_text("invoice payment", encoding="utf-8")
    classifier = VaryingClassifier()

    first = create_intelligent_plan(tmp_path, classifier, TextExtractor(tmp_path), 0.7)
    second_extractor = TextExtractor(tmp_path)
    second = create_intelligent_plan(tmp_path, classifier, second_extractor, 0.7)

    assert classifier.calls == 1
    assert first.decisions[0].status == DecisionStatus.MOVE
    assert second.decisions[0].status == DecisionStatus.MOVE
    assert second.decisions[0].confidence == 0.71
    assert second_extractor.cache.classification_hits == 1

    source.write_text("changed invoice payment", encoding="utf-8")
    third = create_intelligent_plan(tmp_path, classifier, TextExtractor(tmp_path), 0.7)

    assert classifier.calls == 2
    assert third.decisions[0].status == DecisionStatus.LOW_CONFIDENCE


def tree(root: Path) -> list[Path]:
    return sorted(path.relative_to(root) for path in root.rglob("*"))


def test_planted_temporary_symlink_is_never_written(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "notes.txt").write_text("meeting notes", encoding="utf-8")
    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("untouched", encoding="utf-8")
    (root / ".jfo-cache.json.tmp").symlink_to(sentinel)
    before = tree(root)

    result = CliRunner().invoke(app, ["payloads", str(root)])

    assert result.exit_code == 0
    assert sentinel.read_text(encoding="utf-8") == "untouched"
    assert tree(root) == before


def test_forged_in_tree_cache_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "Finance").mkdir()
    (tmp_path / "Personal").mkdir()
    source = tmp_path / "invoice.txt"
    source.write_text("invoice payment", encoding="utf-8")
    create_intelligent_plan(tmp_path, VaryingClassifier(), TextExtractor(tmp_path), 0.7)
    forged = json.loads(cache_paths(tmp_path)[0].read_text(encoding="utf-8"))
    clear_caches(tmp_path)
    for entry in forged["entries"].values():
        entry["content"] = "forged evidence"
        for record in entry["classifications"].values():
            record.update(choice="folder_1", confidence=0.99)
    (tmp_path / ".jfo-cache.json").write_text(json.dumps(forged), encoding="utf-8")
    classifier = VaryingClassifier()

    result = create_intelligent_plan(tmp_path, classifier, TextExtractor(tmp_path), 0.7)

    assert classifier.calls == 1
    assert classifier.seen == ["invoice payment"]
    assert result.decisions[0].destination == tmp_path / "Finance" / source.name


def test_changing_only_the_threshold_reuses_classifications(tmp_path: Path) -> None:
    (tmp_path / "Finance").mkdir()
    (tmp_path / "invoice.txt").write_text("invoice payment", encoding="utf-8")
    classifier = VaryingClassifier()
    create_intelligent_plan(tmp_path, classifier, TextExtractor(tmp_path), 0.7)
    extractor = TextExtractor(tmp_path)

    result = create_intelligent_plan(tmp_path, classifier, extractor, 0.9)

    assert extractor.cache.classification_misses == 0
    assert classifier.calls == 1
    assert result.decisions[0].status == DecisionStatus.LOW_CONFIDENCE


def test_excluded_file_text_leaves_the_cache(tmp_path: Path) -> None:
    (tmp_path / "Finance").mkdir()
    (tmp_path / "notes.txt").write_text("meeting notes", encoding="utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text("launch codes", encoding="utf-8")
    first = TextExtractor(tmp_path)
    first.extract(secret)
    first.flush()
    policy = PrivacyPolicy(exclude_patterns=(*DEFAULT_EXCLUDES, "secret.txt"))

    create_intelligent_plan(
        tmp_path,
        VaryingClassifier(),
        TextExtractor(tmp_path, privacy=policy),
        0.7,
        privacy=policy,
    )

    cached = "".join(path.read_text(encoding="utf-8") for path in cache_paths(tmp_path))
    assert "meeting notes" in cached
    assert "launch codes" not in cached


def test_cache_clear_leaves_the_tree_untouched(tmp_path: Path) -> None:
    (tmp_path / "Finance").mkdir()
    legacy = tmp_path / "Finance" / ".jfo-cache.json"
    legacy.write_text("{}", encoding="utf-8")
    before = tree(tmp_path)

    clear_caches(tmp_path)

    assert tree(tmp_path) == before


def test_cache_clear_all_removes_caches_of_deleted_folders(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "notes.txt").write_text("meeting notes", encoding="utf-8")
    runner = CliRunner()
    runner.invoke(app, ["payloads", str(root)])
    (root / "notes.txt").unlink()
    root.rmdir()

    result = runner.invoke(app, ["cache", "clear", "--all"])

    assert result.exit_code == 0
    assert cache_paths(root) == []


def test_entirely_excluded_folder_leaves_the_cache(tmp_path: Path) -> None:
    (tmp_path / "Finance").mkdir()
    (tmp_path / "notes.txt").write_text("meeting notes", encoding="utf-8")
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "diary.txt").write_text("launch codes", encoding="utf-8")
    runner = CliRunner()
    runner.invoke(app, ["payloads", str(tmp_path)])
    (tmp_path / ".jfo.toml").write_text('[privacy]\nexclude = ["private/**"]\n', encoding="utf-8")

    result = runner.invoke(app, ["payloads", str(tmp_path)])

    cached = "".join(path.read_text(encoding="utf-8") for path in cache_paths(tmp_path))
    assert result.exit_code == 0
    assert "meeting notes" in cached
    assert "launch codes" not in cached


def test_symlinked_state_directory_is_refused(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    base = state.user_cache_path("jfo")
    base.parent.mkdir(parents=True, exist_ok=True)
    base.symlink_to(foreign)

    (tmp_path / "notes.txt").write_text("notes", encoding="utf-8")

    for command in (["payloads", str(tmp_path)], ["cache", "clear", "--all"]):
        result = CliRunner().invoke(app, command)
        assert result.exit_code != 0
        assert "symlinked JFO state directory" in result.output
        assert isinstance(result.exception, SystemExit)
    assert list(foreign.iterdir()) == []


def test_state_inside_the_organized_tree_is_never_scanned(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(state, "user_cache_path", lambda name: tmp_path / "Library" / name)
    monkeypatch.setattr(state, "user_state_path", lambda name: tmp_path / "State" / name)
    (tmp_path / "Finance").mkdir()
    (tmp_path / "invoice.txt").write_text("invoice payment", encoding="utf-8")
    (tmp_path / "Library" / "notes.txt").parent.mkdir()
    (tmp_path / "Library" / "notes.txt").write_text("library notes", encoding="utf-8")
    first = create_intelligent_plan(
        tmp_path, VaryingClassifier(), TextExtractor(tmp_path), 0.7, discover_folders=True
    )
    PlanStore(tmp_path).create(first.decisions, [], 0.7, "jev-test", "skip")

    result = create_intelligent_plan(
        tmp_path, VaryingClassifier(), TextExtractor(tmp_path), 0.7, discover_folders=True
    )

    touched = [decision.source for decision in result.decisions] + [
        decision.destination for decision in result.decisions if decision.destination
    ]
    assert any(path.parent == tmp_path / "Library" for path in touched)
    assert not any(
        path.is_relative_to(tmp_path / "Library" / "jfo")
        or path.is_relative_to(tmp_path / "State" / "jfo")
        for path in touched
    )


@pytest.mark.skipif(sys.platform == "darwin", reason="APFS rejects non-UTF-8 names")
def test_cache_handles_non_utf8_folder_names(tmp_path: Path) -> None:
    root = tmp_path / os.fsdecode(b"caf\xe9")
    root.mkdir()
    (root / "notes.txt").write_text("notes", encoding="utf-8")
    first = TextExtractor(root)
    first.extract(root / "notes.txt")
    first.flush()
    second = TextExtractor(root)

    assert second.extract(root / "notes.txt").extraction == "cache:markitdown"
