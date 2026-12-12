import errno
import fcntl
import json
import logging
import os
import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .models import Decision, DecisionStatus, ProposedFolder
from .scanner import IGNORED_DIRECTORIES
from .state import plan_directory, private_directory, write_private

logger = logging.getLogger(__name__)

PLAN_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
COMPOUND_SUFFIXES = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst")
LINK_UNSUPPORTED = {errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK}
APPLY_REFUSALS = {
    "applied": "is already applied; use jfo undo {id} to reverse it",
    "undoing": "was interrupted while undoing; run jfo undo {id} to finish",
    "undone": "was undone; run jfo to create a fresh plan",
}


class PlanError(RuntimeError):
    pass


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
            plan_id = f"{now:%Y%m%d-%H%M%S}-{now.microsecond:06x}"
            self._write(plan_id, {"id": plan_id, "created_at": now.isoformat(), **document})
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

            with open(self._journal(plan_id), "w", encoding="utf-8") as journal:
                self._transition(plan_id, document, "applying")
                try:
                    for source, target in self._steps(document):
                        if source is None:
                            target.mkdir()
                        else:
                            move_no_replace(source, target)
                        journal.write(json.dumps([source and str(source), str(target)]) + "\n")
                        journal.flush()
                        os.fsync(journal.fileno())
                        logger.info("[PLAN_APPLY] source=%s target=%s", source, target)
                except BaseException as error:
                    self._roll_back(plan_id, document)
                    if isinstance(error, OSError):
                        raise PlanError(f"apply failed and was rolled back: {error}") from error
                    raise
            self._transition(plan_id, document, "applied")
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
            if document["status"] not in {"applied", "undoing"}:
                raise PlanError(f"plan {plan_id} is {document['status']}, not applied")
            moves = [
                (self._resolve(move["source"]), self._resolve(move["destination"]), move)
                for move in planned_moves(document)
            ]
            for source, destination, move in moves:
                check_undo(source, destination, move["fingerprint"])

            self._transition(plan_id, document, "undoing")
            try:
                for source, destination, _ in reversed(moves):
                    move_back(source, destination)
                    logger.info("[PLAN_UNDO] restored %s", source)
            except OSError as error:
                raise PlanError(
                    f"undo stopped: {error}; fix it, then run jfo undo {plan_id} to finish"
                ) from error
            removed = 0
            for relative in reversed(planned_folders(document)):
                if (folder := self._resolve(relative)).is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
                    removed += 1
            self._transition(plan_id, document, "undone")
        return {"moves": len(moves), "folders": removed, "id": plan_id}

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
        return document

    def documents(self) -> Iterator[dict[str, object]]:
        for path in self._paths():
            try:
                yield read_plan(path)
            except PlanError as error:
                logger.warning("[PLAN] skipped %s", error)

    def latest(self) -> str:
        for document in self.documents():
            if document.get("status") in {"applied", "undoing"}:
                return str(document["id"])
        raise PlanError(
            f"no applied plans found for {self.root}; plans are keyed by the folder's "
            "absolute path, so run from its original location if it moved"
        )

    def _validate_apply(self, document: dict[str, object]) -> None:
        folders: set[Path] = set()
        for folder in map(self._resolve, planned_folders(document)):
            if folder.exists():
                raise stale(f"proposed folder now exists: {folder}")
            if not folder.parent.is_dir() and folder.parent not in folders:
                raise stale(f"parent folder is missing: {folder.parent}")
            folders.add(folder)
        moves = planned_moves(document)
        sources = {str(self._resolve(move["source"])).casefold() for move in moves}
        destinations: set[str] = set()
        for move in moves:
            source = self._resolve(move["source"])
            destination = self._resolve(move["destination"])
            if (key := str(destination).casefold()) in destinations:
                raise PlanError(f"plan has duplicate destination: {destination}")
            if key in sources:
                raise PlanError(f"plan moves a file onto another planned source: {destination}")
            destinations.add(key)
            if not source.is_file():
                raise stale(f"source is missing: {source}")
            if fingerprint(source) != move["fingerprint"]:
                raise stale(f"source changed: {source}")
            if destination.exists():
                raise stale(f"destination exists: {destination}")
            if not destination.parent.is_dir() and destination.parent not in folders:
                raise stale(f"destination folder is missing: {destination.parent}")

    def _roll_back(self, plan_id: str, document: dict[str, object]) -> None:
        journal = self._journal(plan_id)
        done = journal.read_text(encoding="utf-8").count("\n") if journal.exists() else 0
        steps = self._steps(document)
        if done < len(steps) and started(*steps[done]):
            done += 1
        logger.warning("[PLAN_ROLLBACK] id=%s reversing %d step(s)", plan_id, done)
        try:
            for source, target in reversed(steps[:done]):
                if source is not None:
                    move_back(source, target)
                elif target.is_dir() and not any(target.iterdir()):
                    target.rmdir()
        except OSError as error:
            raise PlanError(
                f"rollback of plan {plan_id} stopped: {error}; fix it, then run "
                f"jfo apply {plan_id} or jfo undo {plan_id} to finish the rollback"
            ) from error
        self._transition(plan_id, document, "preview")
        journal.unlink(missing_ok=True)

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
        self._write(plan_id, document)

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
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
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

    def _write(self, plan_id: str, document: dict[str, object]) -> None:
        write_private(self.directory / f"{plan_id}.json", json.dumps(document, indent=2))

    def _prune(self, keep: int = 20) -> None:
        for path in self._paths()[keep:]:
            try:
                status = read_plan(path).get("status")
            except PlanError:
                continue
            if status in {"preview", "undone"}:
                path.unlink()


def read_plan(path: Path) -> dict[str, object]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PlanError(f"unreadable plan file {path.name}: {error}") from error


def planned_folders(document: dict[str, object]) -> list[str]:
    return sorted(
        (item["path"] for item in document["folders"]), key=lambda path: len(Path(path).parts)
    )


def planned_moves(document: dict[str, object]) -> list[dict[str, object]]:
    return [item for item in document["decisions"] if item["status"] == DecisionStatus.MOVE]


def stale(reason: str) -> PlanError:
    return PlanError(f"plan is stale; {reason}; run jfo to create a fresh plan")


def started(source: Path | None, target: Path) -> bool:
    return target.exists() and (
        source is None or not source.exists() or os.path.samefile(source, target)
    )


def check_undo(source: Path, destination: Path, expected: str) -> None:
    if source.exists() and destination.exists() and os.path.samefile(source, destination):
        return
    if source.exists() and destination.exists():
        raise PlanError(f"cannot undo; original path now exists: {source}")
    if not source.exists() and not destination.is_file():
        raise PlanError(f"cannot undo; moved file is missing: {destination}")
    if not source.parent.is_dir():
        raise PlanError(f"cannot undo; original folder is missing: {source.parent}")
    if fingerprint(source if source.exists() else destination) != expected:
        raise PlanError(f"cannot undo; moved file changed: {destination}")


def move_back(source: Path, destination: Path) -> None:
    if source.exists() and destination.exists() and os.path.samefile(source, destination):
        destination.unlink()
    elif destination.exists():
        move_no_replace(destination, source)


def move_no_replace(source: Path, destination: Path) -> None:
    try:
        os.link(source, destination, follow_symlinks=False)
    except OSError as error:
        if error.errno not in LINK_UNSUPPORTED:
            raise
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
        os.close(os.open(destination, flags, 0o600))
        try:
            shutil.move(source, destination)
        except BaseException:
            if source.exists():
                destination.unlink()
            raise
    else:
        os.unlink(source)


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
    return path.with_name(f"{stem} ({counter}){path.name[len(stem):]}")


def resolve_collisions(decisions: list[Decision], collision: str) -> None:
    reserved: set[str] = set()
    for decision in decisions:
        if decision.status != DecisionStatus.MOVE or decision.destination is None:
            continue
        destination = decision.destination
        if destination.exists() or str(destination).casefold() in reserved:
            if collision == "skip":
                decision.status = DecisionStatus.COLLISION
                decision.detail = "destination already exists"
                continue
            counter = 1
            while destination.exists() or str(destination).casefold() in reserved:
                destination = numbered(decision.destination, counter)
                counter += 1
            decision.destination = destination
        reserved.add(str(destination).casefold())
