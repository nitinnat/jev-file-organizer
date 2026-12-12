import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jev_file_organizer import state
from jev_file_organizer.cli import app
from jev_file_organizer.models import Decision, DecisionStatus, ProposedFolder
from jev_file_organizer.plans import PlanError, PlanStore


def decision_for(source: Path, destination: Path) -> Decision:
    return Decision(
        source=source,
        destination=destination,
        choice="folder_0",
        confidence=0.92,
        status=DecisionStatus.MOVE,
        extraction="markitdown",
    )


def test_plan_creates_moves_and_undoes_folder(tmp_path: Path) -> None:
    source = tmp_path / "invoice.txt"
    source.write_text("invoice", encoding="utf-8")
    folder = tmp_path / "Finance"
    decision = decision_for(source, folder / source.name)
    store = PlanStore(tmp_path)
    plan_id = store.create(
        [decision],
        [ProposedFolder(folder, 0.88, (source,))],
        threshold=0.7,
        model="jev-test",
        collision="skip",
    )

    applied = store.apply(plan_id)

    assert applied == {"moves": 1, "folders": 1, "id": plan_id}
    assert (folder / source.name).is_file()
    assert not source.exists()

    undone = store.undo(plan_id)

    assert undone == {"moves": 1, "folders": 1, "id": plan_id}
    assert source.is_file()
    assert not folder.exists()


def test_stale_plan_refuses_all_changes(tmp_path: Path) -> None:
    source = tmp_path / "report.txt"
    source.write_text("original", encoding="utf-8")
    folder = tmp_path / "Reports"
    store = PlanStore(tmp_path)
    plan_id = store.create(
        [decision_for(source, folder / source.name)],
        [ProposedFolder(folder, 0.9, (source,))],
        threshold=0.7,
        model="jev-test",
        collision="skip",
    )
    source.write_text("changed and longer", encoding="utf-8")

    with pytest.raises(PlanError, match="source changed"):
        store.apply(plan_id)

    assert source.is_file()
    assert not folder.exists()


def preview(root: Path) -> str:
    source = root / "invoice.txt"
    source.write_text("invoice", encoding="utf-8")
    folder = root / "Finance"
    return PlanStore(root).create(
        [decision_for(source, folder / source.name)],
        [ProposedFolder(folder, 0.88, (source,))],
        threshold=0.7,
        model="jev-test",
        collision="skip",
    )


def test_previews_leave_the_organized_tree_unchanged(tmp_path: Path) -> None:
    (tmp_path / "invoice.txt").write_text("invoice", encoding="utf-8")
    before = sorted(tmp_path.rglob("*"))

    preview(tmp_path)

    assert sorted(tmp_path.rglob("*")) == before


def test_planted_plan_directory_is_never_pruned_or_written(tmp_path: Path) -> None:
    root = tmp_path / "root"
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    for index in range(25):
        (foreign / f"{index}.json").write_text('{"status": "preview"}', encoding="utf-8")
    (root / ".jfo").mkdir(parents=True)
    (root / ".jfo" / "plans").symlink_to(foreign)
    before = sorted(foreign.iterdir())

    for _ in range(3):
        preview(root)

    assert sorted(foreign.iterdir()) == before


def test_undo_ignores_planted_in_tree_plans(tmp_path: Path) -> None:
    (tmp_path / ".jfo" / "plans").mkdir(parents=True)
    (tmp_path / ".jfo" / "plans" / "planted.json").write_text(
        json.dumps(
            {
                "id": "planted",
                "status": "applied",
                "root": str(tmp_path),
                "decisions": [],
                "folders": [],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(PlanError, match="no applied plans"):
        PlanStore(tmp_path).undo()


def test_plan_ids_cannot_escape_the_plan_directory(tmp_path: Path) -> None:
    with pytest.raises(PlanError, match="invalid plan id"):
        PlanStore(tmp_path).undo("../../evil")
    with pytest.raises(PlanError, match="invalid plan id"):
        PlanStore(tmp_path).apply("../evil")


def test_plan_file_must_match_its_id(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = preview(tmp_path)
    impostor = "20000101-000000-abcdef"
    (store.directory / f"{impostor}.json").write_bytes(
        (store.directory / f"{plan_id}.json").read_bytes()
    )

    with pytest.raises(PlanError, match="does not match"):
        store.apply(impostor)


def test_undo_after_moving_the_root_explains_plan_keys(tmp_path: Path) -> None:
    original = tmp_path / "original"
    original.mkdir()
    PlanStore(original).apply(preview(original))
    moved = original.rename(tmp_path / "moved")

    with pytest.raises(PlanError, match="absolute path"):
        PlanStore(moved).undo()


def test_state_directories_are_private(tmp_path: Path) -> None:
    preview(tmp_path)
    home = state.user_state_path("jfo")

    for directory in [home, *(path for path in home.rglob("*") if path.is_dir())]:
        assert directory.stat().st_mode & 0o777 == 0o700


def test_replacement_tree_at_the_same_path_cannot_undo(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    PlanStore(root).apply(preview(root))
    root.rename(tmp_path / "original")
    root.mkdir()
    (root / "Finance").mkdir()
    (tmp_path / "original" / "Finance" / "invoice.txt").rename(root / "Finance" / "invoice.txt")

    with pytest.raises(PlanError, match="different root"):
        PlanStore(root).undo()


def test_clearing_all_caches_keeps_plans_with_shared_bases(tmp_path: Path, monkeypatch) -> None:
    shared = tmp_path / "shared"
    monkeypatch.setattr(state, "user_cache_path", lambda name: shared / name)
    monkeypatch.setattr(state, "user_state_path", lambda name: shared / name)
    root = tmp_path / "root"
    root.mkdir()
    store = PlanStore(root)
    plan_id = preview(root)
    store.apply(plan_id)

    result = CliRunner().invoke(app, ["cache", "clear", "--all"])

    assert result.exit_code == 0
    assert store.undo()["id"] == plan_id
