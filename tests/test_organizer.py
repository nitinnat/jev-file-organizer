import weakref
from pathlib import Path
from types import SimpleNamespace

import pytest

from jev_file_organizer import cache, organizer
from jev_file_organizer.cache import cache_paths
from jev_file_organizer.extraction import TextExtractor
from jev_file_organizer.folder_config import FolderGuidance, load_privacy_policy
from jev_file_organizer.models import Decision, DecisionStatus, FileEvidence, FolderOption
from jev_file_organizer.organizer import create_intelligent_plan, create_plan
from jev_file_organizer.plans import resolve_collisions
from jev_file_organizer.privacy import PrivacyError
from jev_file_organizer.scanner import child_folders, creatable, scan


class KeywordClassifier:
    def classify(
        self,
        parent: Path,
        evidence: list[FileEvidence],
        destinations: list[FolderOption],
        threshold: float,
        guidance: FolderGuidance,
    ) -> list[Decision]:
        decisions = []
        for item in evidence:
            destination = next(
                (
                    option.path
                    for option in destinations
                    if option.path.name.lower() in item.content.lower()
                ),
                None,
            )
            confidence = 0.9 if destination else 0.8
            decisions.append(
                Decision(
                    source=item.path,
                    destination=destination / item.path.name if destination else None,
                    choice=destination.name if destination else "none",
                    confidence=confidence,
                    status=DecisionStatus.MOVE if destination else DecisionStatus.NO_MATCH,
                    extraction=item.extraction,
                )
            )
        return decisions


def test_recursive_plan_uses_immediate_child_folders(tmp_path: Path) -> None:
    (tmp_path / "Work" / "Reports").mkdir(parents=True)
    (tmp_path / "Personal").mkdir()
    (tmp_path / "work-item.txt").write_text("Work planning", encoding="utf-8")
    (tmp_path / "Work" / "report.txt").write_text("Reports metrics", encoding="utf-8")
    (tmp_path / "unmatched.txt").write_text("No useful category", encoding="utf-8")

    decisions, _ = create_plan(tmp_path, KeywordClassifier(), TextExtractor(tmp_path), 0.7)

    assert len(decisions) == 3
    assert sum(decision.status == DecisionStatus.MOVE for decision in decisions) == 2
    destinations = {decision.source.name: decision.destination for decision in decisions}
    assert destinations["work-item.txt"] == tmp_path / "Work" / "work-item.txt"
    assert destinations["report.txt"] == tmp_path / "Work" / "Reports" / "report.txt"
    assert destinations["unmatched.txt"] is None


def test_plan_routes_file_through_complete_existing_hierarchy(tmp_path: Path) -> None:
    (tmp_path / "Finance" / "Taxes" / "2026").mkdir(parents=True)
    source = tmp_path / "invoice.txt"
    source.write_text("Finance Taxes 2026", encoding="utf-8")

    decisions, _ = create_plan(tmp_path, KeywordClassifier(), TextExtractor(tmp_path), 0.7)

    assert len(decisions) == 1
    assert decisions[0].destination == tmp_path / "Finance" / "Taxes" / "2026" / source.name
    assert decisions[0].detail == (
        "Finance (0.90) → Finance/Taxes (0.90) → Finance/Taxes/2026 (0.90)"
    )

def test_hierarchical_route_stops_at_last_approved_parent(tmp_path: Path) -> None:
    (tmp_path / "Finance" / "Taxes").mkdir(parents=True)
    source = tmp_path / "invoice.txt"
    source.write_text("Finance invoice", encoding="utf-8")

    decisions, _ = create_plan(tmp_path, KeywordClassifier(), TextExtractor(tmp_path), 0.7)

    assert decisions[0].destination == tmp_path / "Finance" / source.name
    assert decisions[0].status == DecisionStatus.MOVE


def test_collision_resolution_skips_existing_destination(tmp_path: Path) -> None:
    destination_folder = tmp_path / "Receipts"
    destination_folder.mkdir()
    source = tmp_path / "invoice.txt"
    destination = destination_folder / source.name
    source.write_text("new", encoding="utf-8")
    destination.write_text("existing", encoding="utf-8")
    decision = Decision(
        source=source,
        destination=destination,
        choice="Receipts",
        confidence=0.95,
        status=DecisionStatus.MOVE,
        extraction="markitdown",
    )

    resolve_collisions([decision], "skip")

    assert decision.status == DecisionStatus.COLLISION
    assert source.exists()
    assert destination.read_text(encoding="utf-8") == "existing"


def test_excluded_folder_is_not_a_destination(tmp_path: Path) -> None:
    (tmp_path / "private").mkdir()
    (tmp_path / ".jfo.toml").write_text('[privacy]\nexclude = ["private"]\n', encoding="utf-8")
    (tmp_path / "memo.txt").write_text("private memo", encoding="utf-8")

    decisions, _ = create_plan(
        tmp_path,
        KeywordClassifier(),
        TextExtractor(tmp_path),
        0.7,
        privacy=load_privacy_policy(tmp_path),
    )

    assert decisions[0].destination is None


class RecordingClassifier(KeywordClassifier):
    def __init__(self) -> None:
        self.options: list[str] = []
        self.candidates: list[str] = []

    def classify(self, parent, evidence, destinations, threshold, guidance):
        self.options.extend(option.path.name for option in destinations)
        return super().classify(parent, evidence, destinations, threshold, guidance)

    def discover(self, parent, evidence, corpus, guidance, threshold, min_folder_files):
        self.candidates.extend(corpus.candidate_names)
        return []


def test_excluded_names_never_reach_the_classifier(tmp_path: Path) -> None:
    (tmp_path / ".jfo.toml").write_text(
        '[discovery]\ncandidate_names = ["Private", "Travel"]\n[privacy]\nexclude = ["private"]\n',
        encoding="utf-8",
    )
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text("private memo", encoding="utf-8")
    privacy = load_privacy_policy(tmp_path)

    requested = RecordingClassifier()
    create_intelligent_plan(
        tmp_path,
        requested,
        TextExtractor(tmp_path),
        0.7,
        discover_folders=True,
        requested_folders=("private", "Travel"),
        privacy=privacy,
    )
    discovered = RecordingClassifier()
    create_intelligent_plan(
        tmp_path, discovered, TextExtractor(tmp_path), 0.7, discover_folders=True, privacy=privacy
    )

    assert "private" not in requested.options
    assert "Travel" in requested.options
    assert discovered.candidates == ["Travel"]


def test_planning_drops_cache_entries_of_newly_excluded_files(tmp_path: Path) -> None:
    (tmp_path / "Finance").mkdir()
    (tmp_path / "keep.txt").write_text("keep-text", encoding="utf-8")
    (tmp_path / "drop.txt").write_text("drop-text", encoding="utf-8")
    create_plan(tmp_path, KeywordClassifier(), TextExtractor(tmp_path), 0.7)
    assert any("drop-text" in path.read_text(encoding="utf-8") for path in cache_paths(tmp_path))
    (tmp_path / ".jfo.toml").write_text('[privacy]\nexclude = ["drop.txt"]\n', encoding="utf-8")
    privacy = load_privacy_policy(tmp_path)

    create_plan(
        tmp_path,
        KeywordClassifier(),
        TextExtractor(tmp_path, privacy=privacy),
        0.7,
        privacy=privacy,
    )

    cached = "".join(path.read_text(encoding="utf-8") for path in cache_paths(tmp_path))
    assert "keep-text" in cached
    assert "drop-text" not in cached


def make_folder_tree(root: Path, folders: int, files: int) -> None:
    for folder in range(folders):
        (root / f"Project{folder}" / "Reports").mkdir(parents=True)
        for index in range(files):
            (root / f"Project{folder}" / f"note{index}.txt").write_text("misc", encoding="utf-8")


class CachingClassifier(KeywordClassifier):
    cache_namespace = "keyword"


def test_planning_writes_each_cache_file_once(tmp_path: Path, monkeypatch) -> None:
    make_folder_tree(tmp_path, folders=12, files=2)
    writes = []
    write_private = cache.write_private
    monkeypatch.setattr(
        cache, "write_private", lambda path, text: writes.append(path) or write_private(path, text)
    )

    create_plan(tmp_path, CachingClassifier(), TextExtractor(tmp_path), 0.7)

    assert len(cache_paths(tmp_path)) == 12
    assert sorted(writes) == sorted(cache_paths(tmp_path))


class CountingExtractor(TextExtractor):
    def __init__(self, root: Path) -> None:
        super().__init__(root, cache_enabled=False)
        self.live: weakref.WeakSet[FileEvidence] = weakref.WeakSet()
        self.peak = 0

    def extract(self, path: Path) -> FileEvidence:
        evidence = super().extract(path)
        self.live.add(evidence)
        self.peak = max(self.peak, len(self.live))
        return evidence


def test_planning_extracts_one_folder_at_a_time(tmp_path: Path) -> None:
    make_folder_tree(tmp_path, folders=10, files=3)
    extractor = CountingExtractor(tmp_path)

    decisions, _ = create_plan(tmp_path, KeywordClassifier(), extractor, 0.7)

    assert len(decisions) == 30
    assert extractor.peak <= 6


def test_planning_reports_progress_until_every_file_is_routed(tmp_path: Path) -> None:
    (tmp_path / "Work" / "Reports").mkdir(parents=True)
    (tmp_path / "report.txt").write_text("Work Reports", encoding="utf-8")
    (tmp_path / "other.txt").write_text("misc", encoding="utf-8")
    calls = []

    create_intelligent_plan(
        tmp_path,
        KeywordClassifier(),
        TextExtractor(tmp_path),
        0.7,
        on_progress=lambda done, total, phase: calls.append((done, total, phase)),
    )

    assert [done for done, _, _ in calls] == sorted(done for done, _, _ in calls)
    assert calls[-1] == (2, 2, "done")


def test_planning_flushes_the_cache_periodically(tmp_path: Path, monkeypatch) -> None:
    make_folder_tree(tmp_path, folders=3, files=2)
    monkeypatch.setattr(organizer, "FLUSH_SECONDS", 0.0)
    cached_before_call = []

    class SnapshotClassifier(CachingClassifier):
        def classify(self, parent, evidence, destinations, threshold, guidance):
            cached_before_call.append(len(cache_paths(tmp_path)))
            return super().classify(parent, evidence, destinations, threshold, guidance)

    create_plan(tmp_path, SnapshotClassifier(), TextExtractor(tmp_path), 0.7)

    assert cached_before_call == [0, 1, 2]


def test_privacy_error_keeps_only_checkpointed_cache_entries(tmp_path: Path, monkeypatch) -> None:
    make_folder_tree(tmp_path, folders=2, files=2)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(organizer, "time", SimpleNamespace(perf_counter=lambda: clock.now))

    class SlowThenPrivateClassifier(CachingClassifier):
        def classify(self, parent, evidence, destinations, threshold, guidance):
            if parent.name == "Project1":
                raise PrivacyError("privacy redaction timed out")
            clock.now += organizer.FLUSH_SECONDS
            return super().classify(parent, evidence, destinations, threshold, guidance)

    with pytest.raises(PrivacyError):
        create_plan(tmp_path, SlowThenPrivateClassifier(), TextExtractor(tmp_path), 0.7)

    [saved] = cache_paths(tmp_path)
    assert '"classifications"' in saved.read_text(encoding="utf-8")


def test_plan_staging_folders_are_never_content_or_destinations(tmp_path: Path) -> None:
    staging = tmp_path / ".jfo-20260101-000000-abcdef-Finance"
    staging.mkdir()
    (staging / "stray.txt").write_text("x", encoding="utf-8")
    (tmp_path / "Docs").mkdir()
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")

    batches, folders = scan(tmp_path, include_hidden=True)

    assert [batch.destinations for batch in batches] == [(tmp_path / "Docs",)]
    assert staging not in folders
    assert child_folders(tmp_path, include_hidden=True) == (tmp_path / "Docs",)
    assert not creatable(tmp_path / ".jfo-20260101-000000-abcdef-Other", include_hidden=True)
