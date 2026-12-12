import fnmatch
import glob
import hashlib
import json
import re
import signal
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_EXCLUDES = (
    ".env",
    ".env.*",
    "*.key",
    "*.pem",
    "*.p12",
    "*.pfx",
    "id_rsa",
    "id_ed25519",
)
FOLDS = (str.lower, str.casefold)
REDACTION_SECONDS = 1.0


class PrivacyError(ValueError):
    pass


def anchor(pattern: str, folder: str = "") -> str:
    return f"/{glob.escape(folder)}/{pattern if pattern.startswith('/') else f'**/{pattern}'}"


def glob_parts(pattern: str, fold: Callable[[str], str]) -> tuple[str, ...]:
    text = fold(unicodedata.normalize("NFC", anchor(pattern)))
    return tuple(part for part in text.split("/") if part not in ("", "."))


def glob_match(pattern: tuple[str, ...], path: list[str]) -> bool:
    if not pattern:
        return True
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        return any(glob_match(rest, path[index:]) for index in range(len(path) + 1))
    return bool(path) and fnmatch.fnmatchcase(path[0], head) and glob_match(rest, path[1:])


def raise_timeout(signum: int, frame: object) -> None:
    raise TimeoutError


@dataclass(frozen=True)
class PrivacyPolicy:
    exclude_patterns: tuple[str, ...] = DEFAULT_EXCLUDES
    redact_patterns: tuple[str, ...] = ()
    _excludes: tuple[tuple[tuple[str, ...], ...], ...] = field(init=False, repr=False)
    _redactions: tuple[re.Pattern[str], ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        try:
            compiled = tuple(re.compile(pattern) for pattern in self.redact_patterns)
        except (re.error, OverflowError) as error:
            raise PrivacyError(f"invalid privacy redaction pattern: {error}") from error
        object.__setattr__(self, "_redactions", compiled)
        object.__setattr__(
            self,
            "_excludes",
            tuple(
                tuple(glob_parts(pattern, fold) for pattern in self.exclude_patterns)
                for fold in FOLDS
            ),
        )

    def excludes(self, root: Path, path: Path) -> bool:
        relative = unicodedata.normalize("NFC", path.relative_to(root).as_posix())
        return any(
            glob_match(pattern, fold(relative).split("/"))
            for fold, patterns in zip(FOLDS, self._excludes, strict=True)
            for pattern in patterns
        )

    def allows_child(self, root: Path, parent: Path) -> Callable[[str], bool]:
        return lambda name: not self.excludes(root, parent / name)

    # claim: 2026-10-03-redact-before-cache-and-boundary
    def redact(self, value: str) -> str:
        for pattern in self._redactions:
            if signal.getitimer(signal.ITIMER_REAL)[0]:
                raise PrivacyError("cannot time privacy redaction while another timer is active")
            handler = signal.signal(signal.SIGALRM, raise_timeout)
            try:
                signal.setitimer(signal.ITIMER_REAL, REDACTION_SECONDS)
                value = pattern.sub("[REDACTED]", value)
            except TimeoutError as error:
                raise PrivacyError(f"privacy redaction timed out: {pattern.pattern}") from error
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, handler)
        return value

    def sanitize(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, list):
            return [self.sanitize(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self.sanitize(item) for item in value)
        if isinstance(value, dict):
            return {key: self.sanitize(item) for key, item in value.items()}
        return value

    @property
    def cache_key(self) -> str:
        payload = json.dumps(
            {"exclude": self.exclude_patterns, "redact": self.redact_patterns},
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode()).hexdigest()[:16]
