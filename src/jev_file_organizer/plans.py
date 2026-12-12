import ctypes
import errno
import fcntl
import json
import logging
import os
import re
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO

from .models import Decision, DecisionStatus, ProposedFolder
from .scanner import IGNORED_DIRECTORIES
from .state import plan_directory, private_directory, sync, sync_directory, write_private

logger = logging.getLogger(__name__)

PLAN_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
COMPOUND_SUFFIXES = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst")
RENAME_UNSUPPORTED = {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}
LINK_UNSUPPORTED = {errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK}
INTERRUPTED = {"applying", "undoing"}
APPLY_REFUSALS = {
    "applied": "is already applied; use jfo undo {id} to reverse it",
    "undoing": "was interrupted while undoing; run jfo undo {id} to finish",
    "undone": "was undone; run jfo to create a fresh plan",
}
LIBC = ctypes.CDLL(None, use_errno=True)


class PlanError(RuntimeError):
    pass


class Journal:
    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.touched: set[Path] = set()

    def record(self, *entry: str | int | None) -> None:
        self.stream.write(json.dumps(entry) + "\n")
        self.stream.flush()
        sync(self.stream.fileno())

    def step(self, source: Path | None, target: Path) -> None:
        key = (source and str(source), str(target))
        self.record("begin", *key, *(identity(source) if source else ()))
        try:
            if source is None:
                target.mkdir()
            else:
                move_no_replace(source, target, lambda: self.record("linked", *key))
        except FileExistsError:
            self.record("abort", *key)
            raise
        self.touched.update({target.parent, *([source.parent] if source else [])})
        self.record("done", *key)

    def sync_touched(self) -> None:
        for directory in self.touched:
            if directory.is_dir():
                sync_directory(directory)


@contextmanager
def open_journal(path: Path, kind: str | None = None) -> Iterator[Journal]:
    with open(path, "w" if kind else "a", encoding="utf-8") as stream:
        journal = Journal(stream)
        if kind:
            journal.record(kind)
            sync_directory(path.parent)
        yield journal


class PlanStore:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.directory = plan_directory(self.root)

    def create(
        self,
        decisions: list[Decision],
        proposed_folders: list[ProposedFolder],
        threshold: float,
        model: str,
        collision: str,
    ) -> str:
        fingerprints = [fingerprint(decision.source) for decision in decisions]
        for decision, stamp in zip(decisions, fingerprints, strict=True):
            if stamp is None:
                decision.status = DecisionStatus.MISSING
                decision.detail = "file vanished before the plan was saved"
        resolve_collisions(decisions, collision)
        document = {
            "version": 1,
            "status": "preview",
            "root": str(self.root),
            "root_id": self._root_id(),
            "threshold": threshold,
            "model": model,
            "folders": [
                {
                    "path": self._relative(folder.path),
                    "confidence": folder.confidence,
                    "supporting_files": [
                        self._relative(path) for path in folder.supporting_files
                    ],
                    "request_id": folder.request_id,
                    "rationale": folder.rationale,
                }
                for folder in proposed_folders
            ],
            "decisions": [
                self._serialize_decision(decision, stamp)
                for decision, stamp in zip(decisions, fingerprints, strict=True)
            ],
        }
        with self._locked():
            now = datetime.now(UTC)
            while True:
                plan_id = f"{now:%Y%m%d-%H%M%S}-{now.microsecond:06x}"
                try:
                    write_private(
                        self.directory / f"{plan_id}.json",
                        json.dumps(
                            {"id": plan_id, "created_at": now.isoformat(), **document}, indent=2
                        ),
                        exclusive=True,
                    )
                    break
                except FileExistsError:
                    now += timedelta(microseconds=1)
            self._prune()
        logger.info("[PLAN] created id=%s decisions=%d", plan_id, len(decisions))
        return plan_id

    def apply(self, plan_id: str) -> dict[str, object]:
        with self._locked():
            document = self.load(plan_id)
            if document["status"] == "applying":
                self._roll_back(plan_id, document)
            if refusal := APPLY_REFUSALS.get(document["status"]):
                raise PlanError(f"plan {plan_id} {refusal.format(id=plan_id)}")
            self._validate_apply(document)

            with open_journal(self._journal(plan_id), "apply") as journal:
                try:
                    self._transition(plan_id, document, "applying")
                    for source, target in self._steps(document):
                        journal.step(source, target)
                        logger.info("[PLAN_APPLY] source=%s target=%s", source, target)
                    journal.sync_touched()
                    self._transition(plan_id, document, "applied")
                except BaseException as error:
                    if self._stored_status(plan_id) == "applied":
                        self._journal(plan_id).unlink(missing_ok=True)
                        if isinstance(error, OSError):
                            raise PlanError(
                                f"plan {plan_id} was applied, but finishing it failed: {error}"
                            ) from error
                        raise
                    self._roll_back(plan_id, document)
                    if isinstance(error, OSError):
                        raise PlanError(f"plan {plan_id} rolled back: {error}") from error
                    raise
            self._journal(plan_id).unlink()
        return {
            "moves": len(planned_moves(document)),
            "folders": len(document["folders"]),
            "id": plan_id,
        }

    def undo(self, plan_id: str | None = None) -> dict[str, object]:
        with self._locked():
            plan_id = plan_id or self.latest()
            document = self.load(plan_id)
            if document["status"] == "applying":
                self._roll_back(plan_id, document)
                return {"id": plan_id, "rolled_back": True}
            if document["status"] not in {"applied", "undoing"}:
                raise PlanError(f"plan {plan_id} is {document['status']}, not applied")
            resuming = document["status"] == "undoing"
            records = self._records(plan_id) if resuming else []
            settle(records)
            restored = {(entry[1], entry[2]): entry[3:] for entry in records if entry[0] == "begin"}
            pending = []
            for move in planned_moves(document):
                source = self._resolve(move["source"])
                destination = self._resolve(move["destination"])
                recorded = restored.get((str(destination), str(source)))
                if recorded and identity(source) == recorded:
                    continue
                check_undo(source, destination, move["fingerprint"])
                pending.append((source, destination))

            with open_journal(self._journal(plan_id), None if resuming else "undo") as journal:
                self._transition(plan_id, document, "undoing")
                try:
                    for source, destination in reversed(pending):
                        journal.step(destination, source)
                        logger.info("[PLAN_UNDO] restored %s", source)
                    removed = 0
                    for relative in reversed(planned_folders(document)):
                        folder = self._resolve(relative)
                        if folder.is_dir() and not any(folder.iterdir()):
                            folder.rmdir()
                            journal.touched.add(folder.parent)
                            removed += 1
                    journal.sync_touched()
                except OSError as error:
                    raise PlanError(
                        f"undo stopped: {error}; fix it, then run jfo undo {plan_id} to finish"
                    ) from error
                self._transition(plan_id, document, "undone")
            self._journal(plan_id).unlink()
        return {"moves": len(pending), "folders": removed, "id": plan_id}

    def load(self, plan_id: str) -> dict[str, object]:
        if not PLAN_ID.fullmatch(plan_id):
            raise PlanError(f"invalid plan id: {plan_id}")
        path = self.directory / f"{plan_id}.json"
        if not path.is_file():
            raise PlanError(f"plan not found: {plan_id}")
        document = read_plan(path)
        if document.get("id") != plan_id:
            raise PlanError(f"plan file does not match id: {plan_id}")
        if document.get("root") != str(self.root) or document.get("root_id") != self._root_id():
            raise PlanError("plan belongs to a different root folder")
        document["status"] = self._status(plan_id, document)
        return document

    def documents(self) -> Iterator[dict[str, object]]:
        for path in self._paths():
            try:
                document = read_plan(path)
            except PlanError as error:
                logger.warning("[PLAN] skipped %s", error)
                continue
            document["status"] = self._status(path.stem, document)
            yield document

    def latest(self) -> str:
        for document in self.documents():
            if document["status"] in {"applying", "applied", "undoing"}:
                return str(document["id"])
        raise PlanError(
            f"no applied plans found for {self.root}; plans are keyed by the folder's "
            "absolute path, so run from its original location if it moved"
        )

    def interrupted(self) -> dict[str, object] | None:
        return next((doc for doc in self.documents() if doc["status"] in INTERRUPTED), None)

    def _status(self, plan_id: str, document: dict[str, object]) -> str:
        status = document.get("status")
        kind, last = journal_ends(self._journal(plan_id))
        if kind == "apply" and status in {"preview", "applying"}:
            return "preview" if last == "rolled_back" else "applying"
        if kind == "undo" and status in {"applied", "undoing"}:
            return "undoing"
        return status

    def _stored_status(self, plan_id: str) -> str | None:
        return read_plan(self.directory / f"{plan_id}.json").get("status")

    def _validate_apply(self, document: dict[str, object]) -> None:
        folders: set[Path] = set()
        for folder in map(self._resolve, planned_folders(document)):
            if folder.exists():
                raise stale(f"proposed folder now exists: {folder}")
            if not folder.parent.is_dir() and folder.parent not in folders:
                raise stale(f"parent folder is missing: {folder.parent}")
            folders.add(folder)
        moves = planned_moves(document)
        sources = {self._resolve(move["source"]) for move in moves}
        destinations: set[Path] = set()
        for move in moves:
            source = self._resolve(move["source"])
            destination = self._resolve(move["destination"])
            if destination in destinations:
                raise PlanError(f"plan has duplicate destination: {destination}")
            if destination in sources:
                raise PlanError(f"plan moves a file onto another planned source: {destination}")
            destinations.add(destination)
            if not source.is_file():
                raise stale(f"source is missing: {source}")
            if fingerprint(source) != move["fingerprint"]:
                raise stale(f"source changed: {source}")
            if destination.exists():
                raise stale(f"destination exists: {destination}")
            if not destination.parent.is_dir() and destination.parent not in folders:
                raise stale(f"destination folder is missing: {destination.parent}")

    def _roll_back(self, plan_id: str, document: dict[str, object]) -> None:
        records = self._records(plan_id)
        settle(records)
        begun = {(entry[1], entry[2]): entry[3:] for entry in records if entry[0] == "begin"}
        aborted = {(entry[1], entry[2]) for entry in records if entry[0] == "abort"}
        logger.warning("[PLAN_ROLLBACK] id=%s records=%d", plan_id, len(records))
        try:
            with open_journal(self._journal(plan_id)) as journal:
                for source, target in reversed(self._steps(document)):
                    key = (source and str(source), str(target))
                    if key not in begun or key in aborted:
                        continue
                    if source is None:
                        if target.is_dir() and not any(target.iterdir()):
                            target.rmdir()
                            journal.touched.add(target.parent)
                    elif identity(source) == begun[key]:
                        continue
                    elif identity(target) != begun[key]:
                        logger.warning("[PLAN_ROLLBACK] file is gone: %s", source)
                    elif os.path.lexists(source):
                        raise PlanError(
                            f"cannot roll back; {source} is occupied and the moved file is "
                            f"at {target}; resolve it, then run jfo undo {plan_id}"
                        )
                    else:
                        journal.step(target, source)
                journal.sync_touched()
                journal.record("rolled_back")
        except OSError as error:
            raise PlanError(
                f"rollback of plan {plan_id} stopped: {error}; fix it, then run "
                f"jfo undo {plan_id} to finish the rollback"
            ) from error
        self._transition(plan_id, document, "preview")
        self._journal(plan_id).unlink()

    def _records(self, plan_id: str) -> list[list]:
        journal = self._journal(plan_id)
        if not journal.exists():
            return []
        data = journal.read_bytes()
        complete = data[: data.rfind(b"\n") + 1]
        os.truncate(journal, len(complete))
        return [json.loads(line) for line in complete.splitlines()]

    def _steps(self, document: dict[str, object]) -> list[tuple[Path | None, Path]]:
        return [(None, self._resolve(folder)) for folder in planned_folders(document)] + [
            (self._resolve(move["source"]), self._resolve(move["destination"]))
            for move in planned_moves(document)
        ]

    @contextmanager
    def _locked(self) -> Iterator[None]:
        private_directory(self.directory)
        with open(self.directory / "lock", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PlanError(
                    f"another jfo process is changing plans for {self.root}; "
                    "retry when it finishes"
                ) from None
            yield

    def _transition(self, plan_id: str, document: dict[str, object], status: str) -> None:
        document["status"] = status
        document[f"{status}_at"] = datetime.now(UTC).isoformat()
        write_private(self.directory / f"{plan_id}.json", json.dumps(document, indent=2))

    def _serialize_decision(self, decision: Decision, stamp: str | None) -> dict[str, object]:
        return {
            "source": self._relative(decision.source),
            "destination": (
                self._relative(decision.destination) if decision.destination else None
            ),
            "choice": decision.choice,
            "confidence": decision.confidence,
            "status": decision.status.value,
            "extraction": decision.extraction,
            "probabilities": decision.probabilities,
            "request_id": decision.request_id,
            "detail": decision.detail,
            "fingerprint": stamp,
        }

    def _root_id(self) -> list[int]:
        stat = self.root.stat()
        return [stat.st_dev, stat.st_ino]

    def _relative(self, path: Path) -> str:
        return str(path.resolve().relative_to(self.root))

    def _resolve(self, relative: str) -> Path:
        path = self.root / relative
        path = path.parent.resolve() / path.name
        if path.name in {"", ".", ".."} or not path.is_relative_to(self.root):
            raise PlanError(f"plan path escapes root: {relative}")
        if IGNORED_DIRECTORIES.intersection(path.relative_to(self.root).parts):
            raise PlanError(f"plan path is inside an ignored folder: {relative}")
        return path

    def _journal(self, plan_id: str) -> Path:
        return self.directory / f"{plan_id}.journal"

    def _paths(self) -> list[Path]:
        return sorted(
            (path for path in self.directory.glob("*.json") if PLAN_ID.fullmatch(path.stem)),
            reverse=True,
        )

    def _prune(self, keep: int = 20) -> None:
        for index, path in enumerate(self._paths()):
            try:
                document = read_plan(path)
            except PlanError:
                continue
            status = self._status(path.stem, document)
            if status not in INTERRUPTED:
                self._journal(path.stem).unlink(missing_ok=True)
            if index >= keep and status in {"preview", "undone"}:
                path.unlink()


def read_plan(path: Path) -> dict[str, object]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PlanError(f"unreadable plan file {path.name}: {error}") from error


def journal_ends(path: Path) -> tuple[str | None, str | None]:
    if not path.exists():
        return None, None
    lines = path.read_bytes().split(b"\n")[:-1]
    if not lines:
        return None, None
    return json.loads(lines[0])[0], json.loads(lines[-1])[0]


def planned_folders(document: dict[str, object]) -> list[str]:
    return sorted(
        (item["path"] for item in document["folders"]), key=lambda path: len(Path(path).parts)
    )


def planned_moves(document: dict[str, object]) -> list[dict[str, object]]:
    return [item for item in document["decisions"] if item["status"] == DecisionStatus.MOVE]


def stale(reason: str) -> PlanError:
    return PlanError(f"plan is stale; {reason}; run jfo to create a fresh plan")


def settle(records: list[list]) -> None:
    begun = [index for index, entry in enumerate(records) if entry[0] == "begin"]
    if not begun:
        return
    _, source, target, *recorded = records[begun[-1]]
    kinds = {entry[0] for entry in records[begun[-1] :]}
    if source is None or kinds & {"done", "abort"}:
        return
    source, target = Path(source), Path(target)
    at_source = identity(source) == recorded
    at_target = identity(target) == recorded
    if at_source and at_target and "linked" in kinds:
        target.unlink()
        sync_directory(target.parent)
    elif at_source and at_target:
        raise PlanError(
            f"{source} and {target} are now the same file and JFO cannot tell whether "
            "it linked them; delete the name you do not want"
        )
    elif not (at_source or at_target):
        raise PlanError(
            f"cannot tell where {source} went during an interrupted move to {target}; "
            "check both paths by hand"
        )


def check_undo(source: Path, destination: Path, expected: str) -> None:
    if os.path.lexists(source):
        raise PlanError(f"cannot undo; original path now exists: {source}")
    if not destination.is_file():
        raise PlanError(f"cannot undo; moved file is missing: {destination}")
    if not source.parent.is_dir():
        raise PlanError(f"cannot undo; original folder is missing: {source.parent}")
    if fingerprint(destination) != expected:
        raise PlanError(f"cannot undo; moved file changed: {destination}")


def move_no_replace(source: Path, target: Path, linked: Callable[[], None]) -> None:
    try:
        rename_no_replace(source, target)
        return
    except OSError as error:
        if error.errno == errno.EXDEV:
            raise unsafe_move(source, target, error) from error
        if error.errno not in RENAME_UNSUPPORTED:
            raise
    try:
        os.link(source, target, follow_symlinks=False)
    except OSError as error:
        if error.errno not in LINK_UNSUPPORTED:
            raise
        raise unsafe_move(source, target, error) from error
    linked()
    os.unlink(source)


def unsafe_move(source: Path, target: Path, error: OSError) -> PlanError:
    return PlanError(
        f"cannot move {source} to {target} without risking an overwrite: {error.strerror}"
    )


def rename_no_replace(source: Path, target: Path) -> None:
    if sys.platform == "darwin":
        result = LIBC.renamex_np(os.fsencode(source), os.fsencode(target), 0x4)
    elif hasattr(LIBC, "renameat2"):
        result = LIBC.renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1)
    else:
        raise OSError(errno.ENOSYS, "renameat2 is unavailable")
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(source), None, str(target))


def identity(path: Path) -> list[int] | None:
    try:
        stat = path.lstat()
    except FileNotFoundError:
        return None
    return [stat.st_dev, stat.st_ino]


def fingerprint(path: Path) -> str | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def numbered(path: Path, counter: int) -> Path:
    suffix = next(
        (suffix for suffix in COMPOUND_SUFFIXES if path.name.lower().endswith(suffix)),
        path.suffix,
    )
    stem = path.name[: len(path.name) - len(suffix)]
    return path.with_name(f"{stem} ({counter}){path.name[len(stem) :]}")


def resolve_collisions(decisions: list[Decision], collision: str) -> None:
    reserved: set[Path] = set()
    for decision in decisions:
        if decision.status != DecisionStatus.MOVE or decision.destination is None:
            continue
        destination = decision.destination
        if destination.exists() or destination in reserved:
            if collision == "skip":
                decision.status = DecisionStatus.COLLISION
                decision.detail = "destination already exists"
                continue
            counter = 1
            while destination.exists() or destination in reserved:
                destination = numbered(decision.destination, counter)
                counter += 1
            decision.destination = destination
        reserved.add(destination)
