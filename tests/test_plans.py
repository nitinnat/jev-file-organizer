import errno
import json
import os
import signal
import subprocess
import sys
from datetime import UTC, datetime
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


def three_moves(
    root: Path, names: tuple[str, ...] = ("a.txt", "b.txt", "c.txt"), folder: str = "Finance"
) -> str:
    sources = [root / name for name in names]
    for source in sources:
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(source.name, encoding="utf-8")
    return PlanStore(root).create(
        [decision_for(source, root / folder / source.name) for source in sources],
        [ProposedFolder(root / folder, 0.9, tuple(sources))],
        threshold=0.7,
        model="jev-test",
        collision="skip",
    )


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


MOVED = {
    "Finance": None,
    "Finance/a.txt": b"a.txt",
    "Finance/b.txt": b"b.txt",
    "Finance/c.txt": b"c.txt",
}


def failing_on(call: int, effect, after: bool = False):
    real = plans.move_no_replace
    calls = count(1)

    def move(source: Path, destination: Path) -> None:
        hit = not source.name.startswith(".jfo-") and next(calls) == call
        if hit and not after:
            effect(source, destination)
        real(source, destination)
        if hit and after:
            effect(source, destination)

    return move


def interrupt(source: Path, destination: Path) -> None:
    raise KeyboardInterrupt


CHILD = """
import os, signal, sys
from itertools import count
from pathlib import Path
from jev_file_organizer import plans, state

home, root, plan_id, action, mode, kill_at = sys.argv[1:]
state.user_state_path = lambda name: Path(home) / name
calls = count(1)
rename, unlink = plans.rename_no_replace, os.unlink

def killing_rename(source, target):
    rename(source, target)
    if mode == "folder" and source.name.startswith(".jfo-"):
        os.kill(os.getpid(), signal.SIGKILL)
    if not source.name.startswith(".jfo-") and next(calls) == int(kill_at):
        os.kill(os.getpid(), signal.SIGKILL)

def killing_unlink(path, *args, **kwargs):
    if mode == "final" and str(path).endswith(".journal"):
        os.kill(os.getpid(), signal.SIGKILL)
    unlink(path, *args, **kwargs)

plans.rename_no_replace, os.unlink = killing_rename, killing_unlink
getattr(plans.PlanStore(Path(root)), action)(plan_id)
"""


def in_another_process(
    root: Path, plan_id: str, action: str = "apply", mode: str = "rename", kill_at: int = 0
) -> subprocess.CompletedProcess:
    home = state.user_state_path("jfo").parent
    return subprocess.run(
        [sys.executable, "-c", CHILD, str(home), str(root), plan_id, action, mode, str(kill_at)],
        capture_output=True,
        text=True,
    )


def killed(store: PlanStore, plan_id: str, action: str, kill_at: int = 2, mode="rename") -> None:
    result = in_another_process(store.root, plan_id, action, mode, kill_at)
    assert result.returncode == -signal.SIGKILL, result.stderr


def interrupt_writing(monkeypatch, status: str, error: BaseException, published: bool) -> None:
    real = plans.write_private

    def write(path: Path, text: str, exclusive: bool = False) -> None:
        if f'"status": "{status}"' in text:
            if published:
                real(path, text, exclusive)
            raise error
        real(path, text, exclusive)

    monkeypatch.setattr(plans, "write_private", write)


def test_interrupted_apply_restores_the_tree(tmp_path: Path, monkeypatch) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)
    monkeypatch.setattr(plans, "move_no_replace", failing_on(2, interrupt))

    with pytest.raises(KeyboardInterrupt):
        store.apply(plan_id)

    assert snapshot(tmp_path) == before
    assert store.load(plan_id)["status"] == "preview"
    assert not (store.directory / f"{plan_id}.journal").exists()


def test_interrupt_before_applied_is_published_rolls_back(tmp_path: Path, monkeypatch) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)
    interrupt_writing(monkeypatch, "applied", KeyboardInterrupt(), published=False)

    with pytest.raises(KeyboardInterrupt):
        store.apply(plan_id)

    assert snapshot(tmp_path) == before
    assert store.load(plan_id)["status"] == "preview"


@pytest.mark.parametrize("error", [KeyboardInterrupt(), OSError(errno.EIO, "sync failed")])
def test_failure_after_applied_is_published_keeps_the_apply_and_journal(
    tmp_path: Path, monkeypatch, error: BaseException
) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    interrupt_writing(monkeypatch, "applied", error, published=True)

    with pytest.raises((KeyboardInterrupt, PlanError)):
        store.apply(plan_id)

    assert snapshot(tmp_path) == MOVED
    assert store.load(plan_id)["status"] == "applied"
    assert (store.directory / f"{plan_id}.journal").exists()


def test_hard_killed_apply_is_rolled_back_by_the_next_apply(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    killed(store, plan_id, "apply")
    assert store.load(plan_id)["status"] == "applying"

    assert store.apply(plan_id)["moves"] == 3

    assert snapshot(tmp_path) == MOVED
    assert store.load(plan_id)["status"] == "applied"


def test_hard_killed_apply_is_rolled_back_by_undo(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)
    killed(store, plan_id, "apply", kill_at=3)

    assert store.undo() == {"id": plan_id, "rolled_back": True}

    assert snapshot(tmp_path) == before
    assert store.load(plan_id)["status"] == "preview"


def test_lost_applying_status_is_recovered_from_the_journal(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)
    killed(store, plan_id, "apply")
    path = store.directory / f"{plan_id}.json"
    path.write_text(path.read_text(encoding="utf-8").replace('"applying"', '"preview"'))

    result = CliRunner().invoke(app, ["plans", "--path", str(tmp_path)])
    assert "applying" in result.output

    store.undo(plan_id)
    assert snapshot(tmp_path) == before


def test_hard_killed_undo_finishes_on_rerun(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)
    store.apply(plan_id)
    killed(store, plan_id, "undo")
    assert store.load(plan_id)["status"] == "undoing"

    store.undo()

    assert snapshot(tmp_path) == before
    assert store.load(plan_id)["status"] == "undone"


def test_interrupted_undo_finishes_on_rerun(tmp_path: Path, monkeypatch) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    store.apply(plan_id)
    monkeypatch.setattr(plans, "move_no_replace", failing_on(2, interrupt))

    with pytest.raises(KeyboardInterrupt):
        store.undo(plan_id)
    assert store.load(plan_id)["status"] == "undoing"
    with pytest.raises(PlanError, match=f"run jfo undo {plan_id} to finish"):
        store.apply(plan_id)
    (tmp_path / "c.txt").write_text("edited after it came home", encoding="utf-8")
    monkeypatch.undo()

    assert store.undo()["id"] == plan_id
    assert snapshot(tmp_path) == {
        "a.txt": b"a.txt",
        "b.txt": b"b.txt",
        "c.txt": b"edited after it came home",
    }
    assert store.load(plan_id)["status"] == "undone"


def test_resumed_undo_syncs_folders_of_moves_it_skips(tmp_path: Path, monkeypatch) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path, ("one/a.txt", "two/b.txt", "three/c.txt"))
    store.apply(plan_id)
    monkeypatch.setattr(plans, "move_no_replace", failing_on(2, interrupt))
    with pytest.raises(KeyboardInterrupt):
        store.undo(plan_id)
    monkeypatch.undo()
    events = []
    real_sync, real_write = plans.sync_directory, plans.write_private

    def sync_directory(path: Path) -> None:
        events.append(path)
        real_sync(path)

    def write(path: Path, text: str, exclusive: bool = False) -> None:
        if '"status": "undone"' in text:
            events.append("undone")
        real_write(path, text, exclusive)

    monkeypatch.setattr(plans, "sync_directory", sync_directory)
    monkeypatch.setattr(plans, "write_private", write)

    store.undo(plan_id)

    assert tmp_path / "three" in events[: events.index("undone")]


def test_first_undo_refuses_when_the_moved_file_is_missing(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    store.apply(plan_id)
    (tmp_path / "Finance" / "b.txt").unlink()
    before = snapshot(tmp_path)

    with pytest.raises(PlanError, match="moved file is missing"):
        store.undo(plan_id)

    assert snapshot(tmp_path) == before
    assert store.load(plan_id)["status"] == "applied"


def test_undo_refuses_a_symlink_in_place_of_the_moved_file(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    store.apply(plan_id)
    elsewhere = tmp_path / "elsewhere.txt"
    (tmp_path / "Finance" / "b.txt").rename(elsewhere)
    (tmp_path / "Finance" / "b.txt").symlink_to(elsewhere)

    with pytest.raises(PlanError, match="moved file is missing"):
        store.undo(plan_id)

    assert (tmp_path / "Finance" / "a.txt").is_file()
    assert store.load(plan_id)["status"] == "applied"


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

    with pytest.raises(PlanError, match="inbox is no longer a real folder"):
        store.undo(plan_id)

    assert snapshot(tmp_path) == before
    assert store.load(plan_id)["status"] == "applied"


@pytest.mark.parametrize(
    ("destinations", "error"),
    [
        (["Finance/a.txt", "Finance/a.txt"], "duplicate destination"),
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


def test_destinations_differing_only_in_case(tmp_path: Path) -> None:
    probe = tmp_path / "probe"
    probe.touch()
    case_insensitive = (tmp_path / "PROBE").exists()
    probe.unlink()
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path, ("one/r.txt", "two/R.txt"))
    before = snapshot(tmp_path)

    if case_insensitive:
        with pytest.raises(PlanError, match="rolled back"):
            store.apply(plan_id)
        assert snapshot(tmp_path) == before
    else:
        store.apply(plan_id)
        assert sorted(path.name for path in (tmp_path / "Finance").iterdir()) == ["R.txt", "r.txt"]


def test_case_insensitive_collision_rolls_back(tmp_path: Path, monkeypatch) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path, ("one/r.txt", "two/R.txt"))

    def same_entry(source: Path, destination: Path) -> None:
        os.link(destination.with_name("r.txt"), destination)

    monkeypatch.setattr(plans, "move_no_replace", failing_on(2, same_entry))

    with pytest.raises(PlanError, match="rolled back"):
        store.apply(plan_id)

    assert (tmp_path / "one" / "r.txt").read_bytes() == b"r.txt"
    assert (tmp_path / "two" / "R.txt").read_bytes() == b"R.txt"
    assert store.load(plan_id)["status"] == "preview"


def test_destination_created_just_before_the_move_is_never_overwritten(
    tmp_path: Path, monkeypatch
) -> None:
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


def replace_with_file(old: Path, new: Path) -> None:
    old.write_text("unrelated", encoding="utf-8")


def replace_with_symlink(old: Path, new: Path) -> None:
    old.symlink_to(new)


@pytest.mark.parametrize("replace", [replace_with_file, replace_with_symlink])
def test_recovery_never_deletes_the_only_copy(tmp_path: Path, monkeypatch, replace) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)

    def outsider_then_interrupt(source: Path, destination: Path) -> None:
        replace(source, destination)
        raise KeyboardInterrupt

    monkeypatch.setattr(plans, "move_no_replace", failing_on(2, outsider_then_interrupt, True))

    with pytest.raises(PlanError, match="occupied"):
        store.apply(plan_id)
    monkeypatch.undo()
    with pytest.raises(PlanError, match="occupied"):
        store.undo(plan_id)

    assert (tmp_path / "Finance" / "b.txt").read_bytes() == b"b.txt"
    assert not (tmp_path / "Finance" / "b.txt").is_symlink()
    assert store.load(plan_id)["status"] == "applying"


def test_rollback_replays_recorded_paths_and_refuses_symlinked_folders(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path, ("inbox/a.txt", "inbox/b.txt"))
    killed(store, plan_id, "apply", kill_at=1)
    (tmp_path / "inbox").rename(tmp_path / "saved")
    (tmp_path / "inbox").symlink_to(tmp_path / "saved")

    with pytest.raises(PlanError, match="inbox is no longer a real folder"):
        store.undo(plan_id)

    assert (tmp_path / "Finance" / "a.txt").read_bytes() == b"a.txt"
    assert store.load(plan_id)["status"] == "applying"


def test_rollback_refuses_when_a_moved_file_is_at_neither_name(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    killed(store, plan_id, "apply")
    (tmp_path / "Finance" / "a.txt").unlink()

    with pytest.raises(PlanError, match="no longer at"):
        store.undo(plan_id)

    assert store.load(plan_id)["status"] == "applying"


def test_rollback_keeps_a_folder_it_did_not_create(tmp_path: Path, monkeypatch) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)
    real_mkdir = Path.mkdir

    def outsider_creates_it_first(path: Path, *args, **kwargs) -> None:
        real_mkdir(path, *args, **kwargs)
        if path.name.startswith(".jfo-"):
            real_mkdir(tmp_path / "Finance")

    monkeypatch.setattr(Path, "mkdir", outsider_creates_it_first)

    with pytest.raises(PlanError, match="rolled back"):
        store.apply(plan_id)

    assert snapshot(tmp_path) == {**before, "Finance": None}
    assert store.load(plan_id)["status"] == "preview"


def test_folder_created_just_before_a_crash_is_rolled_back(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    killed(store, plan_id, "apply", kill_at=0, mode="folder")
    assert (tmp_path / "Finance").is_dir()

    store.apply(plan_id)

    assert snapshot(tmp_path) == MOVED


def test_undo_keeps_a_replacement_of_a_folder_it_created(tmp_path: Path) -> None:
    source = tmp_path / "a.txt"
    source.write_text("a", encoding="utf-8")
    store = PlanStore(tmp_path)
    plan_id = store.create(
        [decision_for(source, tmp_path / "Finance" / "a.txt")],
        [
            ProposedFolder(tmp_path / "Finance", 0.9, (source,)),
            ProposedFolder(tmp_path / "Extra", 0.9, (source,)),
        ],
        threshold=0.7,
        model="jev-test",
        collision="skip",
    )
    store.apply(plan_id)
    (tmp_path / "Extra").rename(tmp_path / "Kept")
    (tmp_path / "Extra").mkdir()

    assert store.undo(plan_id)["folders"] == 1

    assert (tmp_path / "Extra").is_dir()
    assert not (tmp_path / "Finance").exists()


def test_link_fallback_is_gone_and_unsafe_moves_are_refused(tmp_path: Path, monkeypatch) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)
    monkeypatch.setattr(plans, "NATIVE_RENAME", None)

    with pytest.raises(PlanError, match="no atomic rename"):
        store.apply(plan_id)

    assert snapshot(tmp_path) == before
    assert store.load(plan_id)["status"] == "preview"


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EINVAL, errno.ENOTSUP, errno.ENOSYS])
def test_moves_without_an_atomic_no_replace_rename_are_refused(
    tmp_path: Path, monkeypatch, code: int
) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)

    def unsupported(source: Path, target: Path) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(plans, "rename_no_replace", unsupported)

    with pytest.raises(PlanError, match="no atomic rename"):
        store.apply(plan_id)

    assert snapshot(tmp_path) == before
    assert store.load(plan_id)["status"] == "preview"


def test_native_rename_refuses_an_existing_target(tmp_path: Path) -> None:
    source = tmp_path / "a.txt"
    source.write_text("a", encoding="utf-8")
    occupied = tmp_path / "occupied.txt"
    occupied.write_text("keep", encoding="utf-8")
    try:
        plans.rename_no_replace(source, occupied)
    except FileExistsError:
        pass
    except OSError as error:
        if error.errno in plans.RENAME_UNSUPPORTED:
            pytest.skip(f"no atomic no-replace rename here: {error.strerror}")
        raise

    plans.rename_no_replace(source, tmp_path / "b.txt")

    assert occupied.read_text(encoding="utf-8") == "keep"
    assert (tmp_path / "b.txt").read_text(encoding="utf-8") == "a"
    assert not source.exists()


@pytest.mark.parametrize(
    ("code", "propagates"), [(errno.EIO, True), (errno.ENOTSUP, False), (errno.EINVAL, False)]
)
def test_full_fsync_errors_propagate_unless_unsupported(
    tmp_path: Path, monkeypatch, code: int, propagates: bool
) -> None:
    def full_fsync(descriptor: int, command: int) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(state, "FULL_FSYNC", 51)
    monkeypatch.setattr(state.fcntl, "fcntl", full_fsync)
    path = tmp_path / "file"
    path.write_text("x", encoding="utf-8")

    with open(path, "rb") as stream:
        if propagates:
            with pytest.raises(OSError):
                state.sync(stream.fileno())
        else:
            state.sync(stream.fileno())


def test_source_vanishing_before_its_move_is_a_conflict(tmp_path: Path, monkeypatch) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    real = plans.write_private

    def vanish(path: Path, text: str, exclusive: bool = False) -> None:
        real(path, text, exclusive)
        if '"status": "applying"' in text:
            (tmp_path / "b.txt").unlink()

    monkeypatch.setattr(plans, "write_private", vanish)

    with pytest.raises(PlanError, match="no longer a regular file"):
        store.apply(plan_id)

    assert sorted(path.name for path in tmp_path.iterdir()) == ["a.txt", "c.txt"]
    assert store.load(plan_id)["status"] == "preview"


def test_a_failed_undo_attempt_never_counts_as_restored(tmp_path: Path, monkeypatch) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    store.apply(plan_id)

    def appear(source: Path, destination: Path) -> None:
        destination.write_text("appeared", encoding="utf-8")

    monkeypatch.setattr(plans, "move_no_replace", failing_on(1, appear))

    with pytest.raises(PlanError, match="undo stopped"):
        store.undo(plan_id)
    monkeypatch.undo()
    with pytest.raises(PlanError, match="original path now exists"):
        store.undo(plan_id)

    assert (tmp_path / "c.txt").read_text(encoding="utf-8") == "appeared"
    assert (tmp_path / "Finance" / "c.txt").read_text(encoding="utf-8") == "c.txt"
    assert store.load(plan_id)["status"] == "undoing"


def test_rerun_rollback_ignores_files_appearing_at_finished_destinations(
    tmp_path: Path, monkeypatch
) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    killed(store, plan_id, "apply", kill_at=3)

    def appear_then_crash(source: Path, target: Path) -> None:
        source.write_text("appeared", encoding="utf-8")
        raise KeyboardInterrupt

    monkeypatch.setattr(plans, "move_no_replace", failing_on(1, appear_then_crash, True))
    with pytest.raises(KeyboardInterrupt):
        store.undo(plan_id)
    monkeypatch.undo()

    assert store.undo(plan_id) == {"id": plan_id, "rolled_back": True}
    assert (tmp_path / "c.txt").read_text(encoding="utf-8") == "c.txt"
    assert store.load(plan_id)["status"] == "preview"


def test_undo_prefers_interrupted_then_most_recently_applied(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    older = three_moves(tmp_path, ("a.txt",), "Old")
    newer = three_moves(tmp_path, ("b.txt",), "New")
    store.apply(newer)
    store.apply(older)

    assert store.latest() == older

    interrupted = three_moves(tmp_path, ("c.txt", "d.txt"), "Mid")
    killed(store, interrupted, "apply", kill_at=1)
    assert store.latest() == interrupted
    other = three_moves(tmp_path, ("e.txt",), "Other")
    with pytest.raises(PlanError, match=f"run jfo undo {interrupted}"):
        store.apply(other)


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


def test_plans_created_in_the_same_instant_never_overwrite(tmp_path: Path, monkeypatch) -> None:
    instant = datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC)

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None) -> datetime:
            return instant

    monkeypatch.setattr(plans, "datetime", FrozenClock)
    store = PlanStore(tmp_path)
    first = preview(tmp_path)
    store.apply(first)

    second = three_moves(tmp_path, ("x.txt",))

    assert first != second
    assert store.load(first)["status"] == "applied"
    assert store.undo()["id"] == first


def test_stale_journal_after_a_finished_apply_is_pruned(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    killed(store, plan_id, "apply", kill_at=0, mode="final")
    assert store.load(plan_id)["status"] == "applied"

    three_moves(tmp_path, ("x.txt",))

    assert list(store.directory.glob("*.journal")) == []
    assert store.load(plan_id)["status"] == "applied"


def test_preview_is_refused_while_a_plan_is_interrupted(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    killed(store, plan_id, "apply")

    result = CliRunner().invoke(app, ["--path", str(tmp_path)])
    assert result.exit_code == 1
    assert f"run jfo undo {plan_id}" in click.unstyle(result.output)

    result = CliRunner().invoke(app, ["undo", "--path", str(tmp_path)])
    assert result.exit_code == 0
    assert "Rolled back the interrupted apply" in click.unstyle(result.output)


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


def test_rename_keeps_compound_suffixes(tmp_path: Path) -> None:
    archive = tmp_path / "Archive"
    archive.mkdir()
    (archive / "a.tar.gz").write_text("existing", encoding="utf-8")
    decisions = [
        decision_for(tmp_path / "a.tar.gz", archive / "a.tar.gz"),
        decision_for(tmp_path / "x" / "a.tar.gz", archive / "a.tar.gz"),
    ]

    plans.resolve_collisions(decisions, "rename")

    assert [decision.destination.name for decision in decisions] == [
        "a (1).tar.gz",
        "a (2).tar.gz",
    ]


def test_another_process_is_refused_while_a_plan_applies(tmp_path: Path, monkeypatch) -> None:
    plan_id = three_moves(tmp_path)
    contenders = []

    def contend(source: Path, destination: Path) -> None:
        contenders.append(in_another_process(tmp_path, plan_id))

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


def test_a_staging_name_collision_keeps_the_existing_folder(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    existing = tmp_path / ".jfo-01020304"
    existing.mkdir()
    (existing / "keep.txt").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(os, "urandom", lambda size: bytes([1, 2, 3, 4]))

    with pytest.raises(PlanError, match="rolled back"):
        store.apply(plan_id)

    assert "kept unrecognised folder" in caplog.text
    assert (existing / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert not (tmp_path / "Finance").exists()
    assert store.load(plan_id)["status"] == "preview"


def test_an_empty_unrecorded_staging_folder_is_removed(tmp_path: Path, monkeypatch, caplog) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    before = snapshot(tmp_path)
    real_mkdir = Path.mkdir

    def crash_after_staging(path: Path, *args, **kwargs) -> None:
        real_mkdir(path, *args, **kwargs)
        if path.name.startswith(".jfo-"):
            raise KeyboardInterrupt

    monkeypatch.setattr(Path, "mkdir", crash_after_staging)

    with pytest.raises(KeyboardInterrupt):
        store.apply(plan_id)

    assert snapshot(tmp_path) == before
    assert "kept unrecognised folder" not in caplog.text
    assert store.load(plan_id)["status"] == "preview"


def test_undo_syncs_the_plan_folder_before_replacing_a_journal(tmp_path: Path, monkeypatch) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    interrupt_writing(monkeypatch, "applied", OSError(errno.EIO, "sync failed"), published=True)
    with pytest.raises(PlanError):
        store.apply(plan_id)
    monkeypatch.undo()
    events = []
    real_sync = plans.sync_directory

    def sync_directory(path: Path) -> None:
        events.append(path)
        real_sync(path)

    def journal_open(path, mode="r", *args, **kwargs):
        if str(path).endswith(".journal") and mode == "w":
            events.append("truncate")
        return open(path, mode, *args, **kwargs)

    monkeypatch.setattr(plans, "sync_directory", sync_directory)
    monkeypatch.setattr(plans, "open", journal_open, raising=False)

    store.undo(plan_id)

    assert store.directory in events[: events.index("truncate")]


def test_undo_never_follows_a_symlinked_created_folder(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    plan_id = three_moves(tmp_path)
    store.apply(plan_id)
    (tmp_path / "Finance").rename(tmp_path / "Archive")
    (tmp_path / "Finance").symlink_to(tmp_path / "Archive")

    with pytest.raises(PlanError, match="Finance is no longer a real folder"):
        store.undo(plan_id)

    assert sorted(path.name for path in (tmp_path / "Archive").iterdir()) == [
        "a.txt",
        "b.txt",
        "c.txt",
    ]
    assert store.load(plan_id)["status"] == "applied"


def test_undo_of_another_plan_is_refused_while_one_is_interrupted(tmp_path: Path) -> None:
    store = PlanStore(tmp_path)
    applied = three_moves(tmp_path, ("a.txt",), "Old")
    store.apply(applied)
    interrupted = three_moves(tmp_path, ("b.txt", "c.txt"), "New")
    killed(store, interrupted, "apply", kill_at=1)

    with pytest.raises(PlanError, match=f"run jfo undo {interrupted}"):
        store.undo(applied)

    assert store.undo(interrupted) == {"id": interrupted, "rolled_back": True}
    assert store.undo(applied)["id"] == applied


def test_new_state_folders_are_synced_into_their_parents(tmp_path: Path, monkeypatch) -> None:
    synced = []
    real_sync = state.sync_directory

    def sync_directory(path: Path) -> None:
        synced.append(path)
        real_sync(path)

    monkeypatch.setattr(state, "sync_directory", sync_directory)
    store = PlanStore(tmp_path)

    preview(tmp_path)

    assert {store.directory.parent, store.directory.parent.parent} <= set(synced)
