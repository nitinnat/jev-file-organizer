import logging
import os
import re
from pathlib import Path

from .models import FolderBatch
from .state import state_directories

logger = logging.getLogger(__name__)


IGNORED_DIRECTORIES = {".git", ".jfo", ".venv", "__pycache__"}
IGNORED_FILES = {".jfo-cache.json", ".jfo.toml"}


STAGING_FOLDER = re.compile(r"\.jfo-[0-9a-f]{8}")


def ignored(name: str) -> bool:
    return name in IGNORED_DIRECTORIES or STAGING_FOLDER.fullmatch(name) is not None


def child_folders(parent: Path, include_hidden: bool = False) -> tuple[Path, ...]:
    if not parent.is_dir():
        return ()
    excluded = state_directories()
    return tuple(
        path
        for path in sorted(parent.iterdir())
        if path.is_dir()
        and not path.is_symlink()
        and not ignored(path.name)
        and path.resolve() not in excluded
        and (include_hidden or not path.name.startswith("."))
    )


def creatable(path: Path, include_hidden: bool = False) -> bool:
    return (
        not os.path.lexists(path)
        and not ignored(path.name)
        and path.name not in IGNORED_FILES
        and (include_hidden or not path.name.startswith("."))
    )


def scan(
    root: Path,
    include_hidden: bool = False,
    include_without_destinations: bool = False,
) -> tuple[list[FolderBatch], tuple[Path, ...]]:
    logger.info("[SCAN] start root=%s include_hidden=%s", root, include_hidden)
    batches: list[FolderBatch] = []
    excluded = state_directories()
    folders: list[Path] = []

    for parent, directory_names, file_names in os.walk(root, followlinks=False):
        parent_path = Path(parent)
        folders.append(parent_path)
        directory_names[:] = sorted(
            name
            for name in directory_names
            if not ignored(name)
            and (include_hidden or not name.startswith("."))
            and not (parent_path / name).is_symlink()
            and (parent_path / name).resolve() not in excluded
        )
        destinations = tuple(parent_path / name for name in directory_names)
        files = tuple(
            path
            for name in sorted(file_names)
            if name not in IGNORED_FILES
            and (include_hidden or not name.startswith("."))
            and not (path := parent_path / name).is_symlink()
            and path.is_file()
        )
        if files and (destinations or include_without_destinations):
            batches.append(
                FolderBatch(parent=parent_path, files=files, destinations=destinations)
            )

    logger.info(
        "[SCAN] complete root=%s batches=%d files=%d",
        root,
        len(batches),
        sum(len(batch.files) for batch in batches),
    )
    return batches, tuple(folders)
