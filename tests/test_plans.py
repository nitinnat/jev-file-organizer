import errno
import json
import os
import signal
import subprocess
import sys
from itertools import count
from pathlib import Path

import click
import pytest
from typer.testing import CliRunner

from jev_file_organizer import plans, state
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


def three_moves(root: Path) -> str:
    sources = [root / name for name in ("a.txt", "b.txt", "c.txt")]
    for source in sources:
        source.write_text(source.name, encoding="utf-8")
    folder = root / "Finance"
    return PlanStore(root).create(
        [decision_for(source, folder / source.name) for source in sources],
        [ProposedFolder(folder, 0.9, tuple(sources))],
        threshold=0.7,
        model="jev-test",
        collision="skip",
    )


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


def failing_on(call: int, effect):
    real = plans.move_no_replace
    calls = count(1)

    def move(source: Path, destination: Path) -> None:
        if next(calls) == call:
            effect(source, destination)
        real(source, destination)

    return move


def interrupt(source: Path, destination: Path) -> None:
    raise KeyboardInterrupt


def link_then_interrupt(source: Path, destination: Path) -> None:
    os.link(source, destination)
    raise KeyboardInterrupt


CHILD = """
import os, signal, sys
from itertools import count
from pathlib import Path
from jev_file_organizer import plans, state

home, root, plan_id, kill_at = sys.argv[1:]
state.user_state_path = lambda name: Path(home) / name
real, calls = plans.move_no_replace, count(1)

def move(source, destination):
    if next(calls) == int(kill_at):
        os.link(source, destination)
        os.kill(os.getpid(), signal.SIGKILL)
    real(source, destination)

plans.move_no_replace = move
plans.PlanStore(Path(root)).apply(plan_id)
"""


def apply_in_another_process(
    root: Path, plan_id: str, kill_at: int = 0
) -> subprocess.CompletedProcess:
    home = state.user_state_path("jfo").parent
    return subprocess.run(
        [sys.executable, "-c", CHILD, str(home), str(root), plan_id, str(kill_at)],
        capture_output=True,
        text=True,
    )


def killed_apply(store: PlanStore, plan_id: str, kill_at: int) -> None:
    assert apply_in_another_process(store.root, plan_id, kill_at).returncode == -signal.SIGKILL
    assert store.load(plan_id)["status"] == "applying"


@pytest.mark.parametrize("effect", [interrupt, link_then_interrupt])
def test_interrupted_apply_restores_the_tree(tmp_path: Path, monkeypatch, effect) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)
    monkeypatch.setattr(plans, "move_no_replace", failing_on(2, effect))

    with pytest.raises(KeyboardInterrupt):
        store.apply(plan_id)

    assert snapshot(tmp_path) == before
    assert store.load(plan_id)["status"] == "preview"
    assert not (store.directory / f"{plan_id}.journal").exists()


def test_hard_killed_apply_is_rolled_back_by_the_next_apply(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    killed_apply(store, plan_id, kill_at=2)

    assert store.apply(plan_id)["moves"] == 3

    assert sorted(path.name for path in (tmp_path / "Finance").iterdir()) == [
        "a.txt",
        "b.txt",
        "c.txt",
    ]
    assert store.load(plan_id)["status"] == "applied"


def test_hard_killed_apply_is_rolled_back_by_undo(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)
    killed_apply(store, plan_id, kill_at=3)

    with pytest.raises(PlanError, match="preview, not applied"):
        store.undo(plan_id)

    assert snapshot(tmp_path) == before
    assert store.load(plan_id)["status"] == "preview"


def test_interrupted_undo_finishes_on_rerun(tmp_path: Path, monkeypatch) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)
    store.apply(plan_id)
    monkeypatch.setattr(plans, "move_no_replace", failing_on(2, interrupt))

    with pytest.raises(KeyboardInterrupt):
        store.undo(plan_id)
    assert store.load(plan_id)["status"] == "undoing"
    with pytest.raises(PlanError, match=f"run jfo undo {plan_id} to finish"):
        store.apply(plan_id)

    assert store.undo()["id"] == plan_id
    assert snapshot(tmp_path) == before
    assert store.load(plan_id)["status"] == "undone"


def test_undo_with_a_missing_original_folder_moves_nothing(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    sources = [inbox / "b.txt", tmp_path / "a.txt"]
    for source in sources:
        source.write_text(source.name, encoding="utf-8")
    folder = tmp_path / "Finance"
    store = PlanStore(tmp_path)
    plan_id = store.create(
        [decision_for(source, folder / source.name) for source in sources],
        [ProposedFolder(folder, 0.9, tuple(sources))],
        threshold=0.7,
        model="jev-test",
        collision="skip",
    )
    store.apply(plan_id)
    inbox.rmdir()
    before = snapshot(tmp_path)

    with pytest.raises(PlanError, match="original folder is missing"):
        store.undo(plan_id)

    assert snapshot(tmp_path) == before
    assert store.load(plan_id)["status"] == "applied"


@pytest.mark.parametrize(
    ("destinations", "error"),
    [
        (["Finance/a.txt", "Finance/a.txt"], "duplicate destination"),
        (["Finance/a.txt", "Finance/A.TXT"], "duplicate destination"),
        (["b.txt", "Finance/b.txt"], "onto another planned source"),
        ([".git/a.txt", "Finance/b.txt"], "ignored folder"),
    ],
)
def test_unsafe_plans_are_rejected_before_any_move(
    tmp_path: Path, destinations: list[str], error: str
) -> None:
    (tmp_path / ".git").mkdir()
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    path = store.directory / f"{plan_id}.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    for decision, destination in zip(document["decisions"], destinations, strict=False):
        decision["destination"] = destination
    path.write_text(json.dumps(document), encoding="utf-8")
    before = snapshot(tmp_path)

    with pytest.raises(PlanError, match=error):
        store.apply(plan_id)

    assert snapshot(tmp_path) == before


def test_destination_created_during_apply_is_never_overwritten(tmp_path: Path, monkeypatch) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)

    def race(source: Path, destination: Path) -> None:
        destination.write_text("someone else", encoding="utf-8")

    monkeypatch.setattr(plans, "move_no_replace", failing_on(2, race))

    with pytest.raises(PlanError, match="rolled back"):
        store.apply(plan_id)

    assert snapshot(tmp_path) == {**before, "Finance": None, "Finance/b.txt": b"someone else"}
    assert store.load(plan_id)["status"] == "preview"


def test_corrupt_plan_files_are_skipped(tmp_path: Path, caplog) -> None:
    store = PlanStore(tmp_path)
    plan_id = preview(tmp_path)
    store.apply(plan_id)
    (store.directory / "29991231-235959-abcdef.json").write_text("{", encoding="utf-8")

    assert store.undo()["id"] == plan_id
    assert "unreadable plan file 29991231-235959-abcdef.json" in caplog.text

    result = CliRunner().invoke(app, ["plans", "--path", str(tmp_path)])
    assert result.exit_code == 0
    assert plan_id in result.output


def test_file_vanishing_before_save_is_skipped(tmp_path: Path) -> None:
    present = tmp_path / "a.txt"
    present.write_text("a", encoding="utf-8")
    folder = tmp_path / "Finance"
    store = PlanStore(tmp_path)
    plan_id = store.create(
        [decision_for(path, folder / path.name) for path in (present, tmp_path / "gone.txt")],
        [ProposedFolder(folder, 0.9, (present,))],
        threshold=0.7,
        model="jev-test",
        collision="skip",
    )

    statuses = {item["source"]: item["status"] for item in store.load(plan_id)["decisions"]}
    assert statuses == {"a.txt": "move", "gone.txt": "missing"}
    assert store.apply(plan_id)["moves"] == 1


def test_rename_keeps_compound_suffixes_and_ignores_case(tmp_path: Path) -> None:
    archive = tmp_path / "Archive"
    archive.mkdir()
    (archive / "a.tar.gz").write_text("existing", encoding="utf-8")
    decisions = [
        decision_for(tmp_path / "a.tar.gz", archive / "a.tar.gz"),
        decision_for(tmp_path / "Notes.txt", archive / "Notes.txt"),
        decision_for(tmp_path / "x" / "notes.txt", archive / "notes.txt"),
    ]

    plans.resolve_collisions(decisions, "rename")

    assert [decision.destination.name for decision in decisions] == [
        "a (1).tar.gz",
        "Notes.txt",
        "notes (1).txt",
    ]


def test_another_process_is_refused_while_a_plan_applies(tmp_path: Path, monkeypatch) -> None:
    plan_id = three_moves(tmp_path)
    contenders = []

    def contend(source: Path, destination: Path) -> None:
        contenders.append(apply_in_another_process(tmp_path, plan_id))

    monkeypatch.setattr(plans, "move_no_replace", failing_on(1, contend))

    PlanStore(tmp_path).apply(plan_id)

    assert contenders[0].returncode == 1
    assert "another jfo process is changing plans" in contenders[0].stderr


def test_reapplying_and_stale_plans_explain_the_next_step(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = preview(tmp_path)
    store.apply(plan_id)

    with pytest.raises(PlanError, match=f"already applied; use jfo undo {plan_id}"):
        store.apply(plan_id)

    stale = preview(tmp_path / "Finance")
    (tmp_path / "Finance" / "invoice.txt").write_text("edited", encoding="utf-8")
    with pytest.raises(PlanError, match="run jfo to create a fresh plan"):
        PlanStore(tmp_path / "Finance").apply(stale)


def test_plans_command_lists_newest_first(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    applied = preview(tmp_path)
    store.apply(applied)
    pending = three_moves(tmp_path)

    result = CliRunner().invoke(app, ["plans", "--path", str(tmp_path)])

    assert result.exit_code == 0
    rows = [
        [cell.strip() for cell in line.strip("│").split("│")]
        for line in click.unstyle(result.output).splitlines()
        if line.startswith("│")
    ]
    assert [(row[0], row[2], row[3]) for row in rows] == [
        (pending, "preview", "3"),
        (applied, "applied", "1"),
    ]


def test_cross_device_moves_keep_fingerprints_and_never_replace(
    tmp_path: Path, monkeypatch
) -> None:
    def cross_device(*args, **kwargs) -> None:
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(os, "link", cross_device)
    source = tmp_path / "a.txt"
    source.write_text("a", encoding="utf-8")
    stamp = plans.fingerprint(source)
    occupied = tmp_path / "occupied.txt"
    occupied.write_text("keep", encoding="utf-8")

    with pytest.raises(FileExistsError):
        plans.move_no_replace(source, occupied)
    plans.move_no_replace(source, tmp_path / "b.txt")

    assert occupied.read_text(encoding="utf-8") == "keep"
    assert not source.exists()
    assert plans.fingerprint(tmp_path / "b.txt") == stamp
