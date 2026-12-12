import ctypes
import errno
import fcntl
import json
import logging
import os
import re
import stat
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO

from .models import Decision, DecisionStatus, ProposedFolder
from .scanner import IGNORED_DIRECTORIES
from .state import plan_directory, private_directory, sync, sync_directory, write_private

logger = logging.getLogger(__name__)
PLAN_STATUSES = ("preview", "applying", "applied", "undoing", "undone")

PLAN_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
COMPOUND_SUFFIXES = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst")
RENAME_UNSUPPORTED = {
    errno.EINVAL,
    errno.ENOTSUP,
    errno.EOPNOTSUPP,
    errno.ENOSYS,
    errno.EXDEV,
}
AT_FDCWD = -100
RENAME_NOREPLACE = 1
RENAME_EXCL = 0x4
INTERRUPTED = {"applying", "undoing"}
APPLY_REFUSALS = {
    "applied": "is already applied; use jfo undo {id} to reverse it",
    "undoing": "was interrupted while undoing; run jfo undo {id} to finish",
    "undone": "was undone; run jfo to create a fresh plan",
}


def bind_native_rename():
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        function = getattr(libc, "renamex_np", None)
        argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    else:
        function = getattr(libc, "renameat2", None)
        argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if function is not None:
        function.argtypes = argtypes
        function.restype = ctypes.c_int
    return function


NATIVE_RENAME = bind_native_rename()


class PlanError(RuntimeError):
    pass


class Journal:
    def __init__(self, stream: TextIO, root: Path) -> None:
        self.stream = stream
        self.root = root

    def record(self, *entry: str | int | None) -> None:
        self.stream.write(json.dumps(entry) + "\n")
        self.stream.flush()
        sync(self.stream.fileno())

    def step(self, source: Path | None, target: Path) -> list[int] | None:
        for path in (source, target):
            if path is not None:
                require_real_parents(self.root, path)
        key = (source and str(source), str(target))
        if source is None:
            staging = target.with_name(f".jfo-{os.urandom(4).hex()}")
            self.record("begin", *key, str(staging))
            staging.mkdir()
            created = identity(staging)
            self.record("staged", *key, *created)
            move_no_replace(staging, target)
            self.record("done", *key, *created)
            return created
        recorded = regular_identity(source)
        if recorded is None:
            raise PlanError(f"plan conflict: {source} is no longer a regular file")
        self.record("begin", *key, *recorded)
        move_no_replace(source, target)
        self.record("done", *key)
        return None


@contextmanager
def open_journal(path: Path, root: Path, kind: str | None = None) -> Iterator[Journal]:
    if kind:
        sync_directory(path.parent)
    with open(path, "w" if kind else "a", encoding="utf-8") as stream:
        journal = Journal(stream, root)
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
    ) -> str:
        fingerprints = [fingerprint(decision.source) for decision in decisions]
        for decision, stamp in zip(decisions, fingerprints, strict=True):
            if stamp is None:
                decision.status = DecisionStatus.MISSING
                decision.detail = "file vanished before the plan was saved"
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
            if interrupted := self.interrupted(excluding=plan_id):
                raise PlanError(
                    f"plan {interrupted['id']} was interrupted while {interrupted['status']}; "
                    f"run jfo undo {interrupted['id']} to recover it first"
                )
            self._validate_apply(document)

            steps = self._steps(document)
            with open_journal(self._journal(plan_id), self.root, "apply") as journal:
                try:
                    self._transition(plan_id, document, "applying")
                    created = {}
                    for source, target in steps:
                        created[target] = journal.step(source, target)
                        logger.info("[PLAN_APPLY] source=%s target=%s", source, target)
                    for folder in document["folders"]:
                        folder["identity"] = created[self._resolve(folder["path"])]
                    sync_directories(path.parent for step in steps for path in step if path)
                    self._transition(plan_id, document, "applied")
                except BaseException as error:
                    if self._stored_status(plan_id) == "applied":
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
            if interrupted := self.interrupted(excluding=plan_id):
                raise PlanError(
                    f"plan {interrupted['id']} was interrupted while {interrupted['status']}; "
                    f"run jfo undo {interrupted['id']} to recover it first"
                )
            resuming = document["status"] == "undoing"
            records = self._records(plan_id) if resuming else []
            begun = {(entry[1], entry[2]): entry[3:] for entry in records if entry[0] == "begin"}
            moves = [
                (self._resolve(move["source"]), self._resolve(move["destination"]), move)
                for move in planned_moves(document)
            ]
            pending = []
            for source, destination, move in moves:
                require_real_parents(self.root, source)
                recorded = begun.get((str(destination), str(source)))
                if recorded and regular_identity(source) == recorded:
                    continue
                require_real_parents(self.root, destination)
                check_undo(source, destination, move["fingerprint"])
                pending.append((source, destination))

            kind = None if resuming else "undo"
            with open_journal(self._journal(plan_id), self.root, kind) as journal:
                self._transition(plan_id, document, "undoing")
                try:
                    for source, destination in reversed(pending):
                        journal.step(destination, source)
                        logger.info("[PLAN_UNDO] restored %s", source)
                    removed = 0
                    for folder in sorted(
                        document["folders"], key=lambda item: len(Path(item["path"]).parts)
                    )[::-1]:
                        path = self._resolve(folder["path"])
                        if not os.path.lexists(path):
                            continue
                        require_real_parents(self.root, path)
                        if remove_owned_folder(path, folder.get("identity")):
                            removed += 1
                    sync_directories(
                        [path.parent for move in moves for path in move[:2]]
                        + [self._resolve(folder["path"]).parent for folder in document["folders"]]
                    )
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
        documents = list(self.documents())
        interrupted = [document for document in documents if document["status"] in INTERRUPTED]
        applied = sorted(
            (document for document in documents if document["status"] == "applied"),
            key=lambda document: document.get("applied_at", ""),
            reverse=True,
        )
        if candidates := interrupted + applied:
            return str(candidates[0]["id"])
        raise PlanError(
            f"no applied plans found for {self.root}; plans are keyed by the folder's "
            "absolute path, so run from its original location if it moved"
        )

    def interrupted(self, excluding: str | None = None) -> dict[str, object] | None:
        return next(
            (
                document
                for document in self.documents()
                if document["status"] in INTERRUPTED and document["id"] != excluding
            ),
            None,
        )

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
            if regular_identity(source) is None:
                raise stale(f"source is missing: {source}")
            if fingerprint(source) != move["fingerprint"]:
                raise stale(f"source changed: {source}")
            if os.path.lexists(destination):
                raise stale(f"destination exists: {destination}")
            if not destination.parent.is_dir() and destination.parent not in folders:
                raise stale(f"destination folder is missing: {destination.parent}")

    def _roll_back(self, plan_id: str, document: dict[str, object]) -> None:
        records = self._records(plan_id)
        split = next(
            (index for index, entry in enumerate(records) if entry[0] == "rollback"), len(records)
        )
        forward = [entry for entry in records[:split] if entry[0] == "begin"]
        staged = {entry[2]: entry[3:] for entry in records[:split] if entry[0] == "staged"}
        logger.info("[PLAN_ROLLBACK] id=%s records=%d", plan_id, len(records))
        try:
            with open_journal(self._journal(plan_id), self.root) as journal:
                journal.record("rollback")
                for _, source, target, *recorded in reversed(forward):
                    target = Path(target)
                    if source is None:
                        staging = Path(recorded[0])
                        if not (os.path.lexists(target) or os.path.lexists(staging)):
                            continue
                        require_real_parents(self.root, target)
                        remove_owned_folder(target, staged.get(str(target)))
                        if os.path.lexists(staging) and not remove_empty_folder(staging):
                            logger.warning("[PLAN_ROLLBACK] kept unrecognised folder %s", staging)
                        continue
                    source = Path(source)
                    require_real_parents(self.root, source)
                    if identity(source) == recorded:
                        continue
                    require_real_parents(self.root, target)
                    if identity(target) != recorded:
                        raise PlanError(
                            f"cannot roll back; the file moved from {source} is no longer at "
                            f"{target}; find it, then run jfo undo {plan_id}"
                        )
                    if os.path.lexists(source):
                        raise PlanError(
                            f"cannot roll back; {source} is occupied and the moved file is "
                            f"at {target}; resolve it, then run jfo undo {plan_id}"
                        )
                    journal.step(target, source)
                sync_directories(
                    Path(path).parent for entry in forward for path in entry[1:3] if path
                )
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
        parts = Path(relative).parts
        if Path(relative).is_absolute() or not parts or ".." in parts:
            raise PlanError(f"plan path escapes root: {relative}")
        if IGNORED_DIRECTORIES.intersection(parts):
            raise PlanError(f"plan path is inside an ignored folder: {relative}")
        return self.root.joinpath(*parts)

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
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PlanError(f"unreadable plan file {path.name}: {error}") from error
    if not valid_plan(document):
        raise PlanError(f"unreadable plan file {path.name}: not a JFO plan")
    return document


def valid_plan(document: object) -> bool:
    return (
        isinstance(document, dict)
        and isinstance(document.get("id"), str)
        and isinstance(document.get("created_at"), str)
        and isinstance(document.get("applied_at", ""), str)
        and document.get("status") in PLAN_STATUSES
        and isinstance(folders := document.get("folders"), list)
        and all(
            isinstance(folder, dict) and isinstance(folder.get("path"), str) for folder in folders
        )
        and isinstance(decisions := document.get("decisions"), list)
        and all(
            isinstance(item, dict)
            and isinstance(item.get("source"), str)
            and isinstance(item.get("status"), str)
            and (
                item["status"] != DecisionStatus.MOVE
                or (isinstance(item.get("destination"), str) and "fingerprint" in item)
            )
            for item in decisions
        )
    )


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


def require_real_parents(root: Path, path: Path) -> None:
    for parent in path.parents:
        if parent == root:
            return
        try:
            real = stat.S_ISDIR(parent.lstat().st_mode)
        except FileNotFoundError:
            real = False
        if not real:
            raise PlanError(f"plan conflict: {parent} is no longer a real folder")


def remove_owned_folder(path: Path, recorded: list[int] | None) -> bool:
    if not recorded or identity(path) != recorded or any(path.iterdir()):
        return False
    path.rmdir()
    return True


def remove_empty_folder(path: Path) -> bool:
    if not stat.S_ISDIR(path.lstat().st_mode) or any(path.iterdir()):
        return False
    path.rmdir()
    return True


def sync_directories(paths: Iterable[Path]) -> None:
    for directory in set(paths):
        if directory.is_dir():
            sync_directory(directory)


def check_undo(source: Path, destination: Path, expected: str) -> None:
    if os.path.lexists(source):
        raise PlanError(f"cannot undo; original path now exists: {source}")
    if regular_identity(destination) is None:
        raise PlanError(f"cannot undo; moved file is missing: {destination}")
    if fingerprint(destination) != expected:
        raise PlanError(f"cannot undo; moved file changed: {destination}")


def move_no_replace(source: Path, target: Path) -> None:
    try:
        rename_no_replace(source, target)
    except OSError as error:
        if error.errno not in RENAME_UNSUPPORTED:
            raise
        raise PlanError(
            f"cannot move {source} to {target}: the filesystem has no atomic rename that "
            f"refuses to replace files ({error.strerror}), and JFO will not risk an overwrite"
        ) from error


def rename_no_replace(source: Path, target: Path) -> None:
    if NATIVE_RENAME is None:
        raise OSError(errno.ENOSYS, "atomic no-replace rename is unavailable")
    if sys.platform == "darwin":
        result = NATIVE_RENAME(os.fsencode(source), os.fsencode(target), RENAME_EXCL)
    else:
        result = NATIVE_RENAME(
            AT_FDCWD, os.fsencode(source), AT_FDCWD, os.fsencode(target), RENAME_NOREPLACE
        )
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(source), None, str(target))


def regular_identity(path: Path) -> list[int] | None:
    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    return [status.st_dev, status.st_ino] if stat.S_ISREG(status.st_mode) else None


def identity(path: Path) -> list[int] | None:
    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    return [status.st_dev, status.st_ino]


def fingerprint(path: Path) -> str | None:
    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    return f"{status.st_size}:{status.st_mtime_ns}"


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
