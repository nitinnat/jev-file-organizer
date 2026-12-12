import json
import shutil
from pathlib import Path

from .models import FileEvidence
from .state import cache_directory, cache_home, digest, write_private

# claim: 2026-09-20-lightweight-local-metadata
CACHE_VERSION = 3


class ExtractionCache:
    def __init__(
        self,
        root: Path,
        enabled: bool = True,
        refresh: bool = False,
        max_pages: int = 5,
        max_chars: int = 12_000,
        max_convert_bytes: int = 32 * 1024 * 1024,
        policy_key: str = "",
    ) -> None:
        self.root = root
        self.directory = cache_directory(root)
        self.enabled = enabled
        self.refresh = refresh
        self.max_pages = max_pages
        self.max_chars = max_chars
        self.max_convert_bytes = max_convert_bytes
        self.policy_key = policy_key
        self.hits = 0
        self.misses = 0
        self.classification_hits = 0
        self.classification_misses = 0
        self._stored: dict[Path, dict[str, object]] = {}
        self._entries: dict[Path, dict[str, object]] = {}
        self._changed: set[Path] = set()

    def get(self, path: Path) -> FileEvidence | None:
        if not self.enabled or self.refresh:
            self.misses += 1
            return None
        entry = self._stored_entries(path.parent).get(path.name)
        if (
            not isinstance(entry, dict)
            or entry.get("fingerprint") != self.fingerprint(path)
            or not isinstance(entry.get("content"), str)
            or not isinstance(entry.get("extraction"), str)
        ):
            self.misses += 1
            return None
        self.hits += 1
        self._keep(path, entry)
        return FileEvidence(
            path=path,
            content=entry["content"],
            extraction=f"cache:{entry['extraction']}",
        )

    def put(self, evidence: FileEvidence) -> None:
        if not self.enabled:
            return
        self._keep(
            evidence.path,
            {
                "fingerprint": self.fingerprint(evidence.path),
                "content": evidence.content,
                "extraction": evidence.extraction.removeprefix("cache:"),
            },
        )

    def get_classification(self, path: Path, key: str) -> dict[str, object] | None:
        if not self.enabled or self.refresh:
            self.classification_misses += 1
            return None
        entry = self._entries.get(path.parent, {}).get(path.name)
        if (
            not isinstance(entry, dict)
            or entry.get("fingerprint") != self.fingerprint(path)
            or not isinstance(entry.get("classifications"), dict)
            or not isinstance(record := entry["classifications"].get(key), dict)
            or not isinstance(record.get("choice"), str)
            or not isinstance(record.get("confidence"), (int, float))
            or not isinstance(record.get("probabilities"), dict)
        ):
            self.classification_misses += 1
            return None
        self.classification_hits += 1
        return record

    def put_classification(
        self,
        path: Path,
        key: str,
        record: dict[str, object],
    ) -> None:
        if not self.enabled:
            return
        entry = self._entries.get(path.parent, {}).get(path.name)
        if not isinstance(entry, dict) or entry.get("fingerprint") != self.fingerprint(path):
            return
        classifications = entry.setdefault("classifications", {})
        if not isinstance(classifications, dict):
            classifications = {}
            entry["classifications"] = classifications
        classifications[key] = record
        self._changed.add(path.parent)

    def flush(self) -> None:
        for folder in self._changed:
            write_private(
                self._path(folder),
                json.dumps(
                    {"version": CACHE_VERSION, "entries": self._entries[folder]},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            )
        self._changed.clear()

    def reconcile(self) -> None:
        if not self.enabled:
            return
        self.flush()
        used = {self._path(folder) for folder in self._entries}
        for path in self.directory.glob("*.json"):
            if path not in used:
                path.unlink()

    def fingerprint(self, path: Path) -> str:
        stat = path.stat()
        return (
            f"v{CACHE_VERSION}:{stat.st_size}:{stat.st_mtime_ns}:"
            f"{self.max_pages}:{self.max_chars}"
            f":{self.policy_key}{':bounded' if stat.st_size > self.max_convert_bytes else ''}"
        )

    def _keep(self, path: Path, entry: dict[str, object]) -> None:
        self._entries.setdefault(path.parent, {})[path.name] = entry
        self._changed.add(path.parent)

    def _path(self, folder: Path) -> Path:
        return self.directory / f"{digest(folder.relative_to(self.root).as_posix())}.json"

    def _stored_entries(self, folder: Path) -> dict[str, object]:
        if folder not in self._stored:
            path = self._path(folder)
            if path.exists():
                try:
                    document = json.loads(path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    document = None
            else:
                document = None
            self._stored[folder] = (
                document["entries"]
                if isinstance(document, dict)
                and document.get("version") == CACHE_VERSION
                and isinstance(document.get("entries"), dict)
                else {}
            )
        return self._stored[folder]


def inspect_caches(root: Path) -> tuple[int, int, int, int]:
    paths = cache_paths(root)
    entries = classifications = size = 0
    for path in paths:
        size += path.stat().st_size
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not isinstance(document, dict) or not isinstance(document.get("entries"), dict):
            continue
        for entry in document["entries"].values():
            if isinstance(entry, dict):
                entries += 1
                records = entry.get("classifications", {})
                classifications += len(records) if isinstance(records, dict) else 0
    return len(paths), entries, classifications, size


def clear_caches(root: Path) -> int:
    paths = cache_paths(root)
    for path in paths:
        path.unlink()
    return len(paths)


def clear_all_caches() -> Path:
    if (home := cache_home()).exists():
        shutil.rmtree(home)
    return home


def cache_paths(root: Path) -> list[Path]:
    return list(cache_directory(root).glob("*.json"))
