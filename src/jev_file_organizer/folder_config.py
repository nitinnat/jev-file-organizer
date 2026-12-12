import tomllib
from dataclasses import dataclass
from pathlib import Path

from .privacy import DEFAULT_EXCLUDES, PrivacyError, PrivacyPolicy, anchor
from .scanner import child_folders

# claim: 2026-09-20-lightweight-local-metadata
CONFIG_NAME = ".jfo.toml"
TEMPLATE = """# description = "Tax returns, receipts, and statements"
description = ""
context = ""
# rules = ["Keep each year's tax documents together"]
rules = []

[discovery]
# candidate_names = ["Taxes", "Receipts"]
candidate_names = []

[privacy]
# exclude = ["private/**", "*.kdbx"]
exclude = []
# redact = ["(?i)account-[0-9]+"]
redact = []
"""


@dataclass(frozen=True)
class FolderConfig:
    description: str = ""
    context: str = ""
    rules: tuple[str, ...] = ()
    candidate_names: tuple[str, ...] = ()
    exclude_patterns: tuple[str, ...] = ()
    redact_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class FolderGuidance:
    context: tuple[str, ...] = ()
    rules: tuple[str, ...] = ()
    candidate_names: tuple[str, ...] = ()


def read_folder_config(folder: Path) -> FolderConfig:
    path = folder / CONFIG_NAME
    if not path.exists():
        return FolderConfig()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ValueError(f"{path}: {error}") from error

    def text(key: str) -> str:
        value = data.get(key, "")
        if not isinstance(value, str):
            raise ValueError(f"{path}: {key} must be a string")
        return value.strip()

    def strings(table: dict, key: str) -> tuple[str, ...]:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"{path}: {key} must be a list of strings")
        return tuple(value)

    def table(key: str) -> dict:
        value = data.get(key, {})
        if not isinstance(value, dict):
            raise ValueError(f"{path}: [{key}] must be a table")
        return value

    discovery = table("discovery")
    privacy = table("privacy")
    redact_patterns = strings(privacy, "redact")
    try:
        PrivacyPolicy(exclude_patterns=(), redact_patterns=redact_patterns)
    except PrivacyError as error:
        raise ValueError(f"{path}: {error}") from error
    return FolderConfig(
        description=text("description"),
        context=text("context"),
        rules=tuple(rule.strip() for rule in strings(data, "rules") if rule.strip()),
        candidate_names=tuple(
            name.strip() for name in strings(discovery, "candidate_names") if name.strip()
        ),
        exclude_patterns=strings(privacy, "exclude"),
        redact_patterns=redact_patterns,
    )


def config_folders(root: Path, include_hidden: bool) -> list[Path]:
    folders = [root]
    for folder in folders:
        folders.extend(child_folders(folder, include_hidden))
    return folders


def load_privacy_policy(root: Path) -> PrivacyPolicy:
    exclude_patterns = DEFAULT_EXCLUDES
    redact_patterns: tuple[str, ...] = ()
    folders = [root]
    for folder in folders:
        config = read_folder_config(folder)
        exclude_patterns += tuple(
            anchor(pattern, folder.relative_to(root).as_posix())
            for pattern in config.exclude_patterns
        )
        redact_patterns += config.redact_patterns
        excluded = PrivacyPolicy(exclude_patterns=exclude_patterns)
        folders.extend(
            child
            for child in child_folders(folder, include_hidden=True)
            if not excluded.excludes(root, child)
        )
    return PrivacyPolicy(exclude_patterns=exclude_patterns, redact_patterns=redact_patterns)


def load_guidance(root: Path, folder: Path) -> FolderGuidance:
    relative = folder.relative_to(root)
    lineage = [root]
    current = root
    for part in relative.parts:
        current /= part
        lineage.append(current)

    configs = [read_folder_config(path) for path in lineage]
    return FolderGuidance(
        context=tuple(config.context for config in configs if config.context),
        rules=tuple(rule for config in configs for rule in config.rules),
        # claim: 2026-10-03-local-folder-candidates
        candidate_names=configs[-1].candidate_names,
    )


def initialize_configs(root: Path, recursive: bool) -> list[Path]:
    created = []
    for folder in config_folders(root, include_hidden=False) if recursive else [root]:
        path = folder / CONFIG_NAME
        if path.exists():
            continue
        path.write_text(TEMPLATE, encoding="utf-8")
        created.append(path)
    return created
