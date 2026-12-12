import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .models import FileEvidence
from .scanner import creatable

TOKEN_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9'-]{2,}")
NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,63}")
STOP_WORDS = {
    "about", "after", "again", "also", "and", "are", "been", "before", "being",
    "between", "but", "can", "could", "document", "file", "for", "from", "had",
    "has", "have", "into", "its", "more", "not", "of", "only", "other", "our",
    "page", "should", "some", "such", "than", "that", "the", "their", "then",
    "there", "these", "they", "this", "through", "to", "under", "very", "was",
    "view", "were", "which", "will", "with", "would", "your", "aarch64", "arm64",
    "updated", "copy", "dsc", "img", "pxl", "scan", "untitled",
}
GENERAL_CATEGORIES = {
    "Finance": {"bank", "billing", "expense", "financial", "invoice", "payment", "revenue"},
    "Receipts": {"amount", "merchant", "paid", "purchase", "receipt", "subtotal", "total"},
    "Taxes": {"deduction", "irs", "tax", "taxable", "w2", "withholding"},
    "Work": {"business", "client", "meeting", "milestone", "project", "quarterly"},
    "Reports": {"analysis", "dashboard", "metric", "report", "results", "summary"},
    "Legal": {"agreement", "contract", "legal", "party", "signature", "terms"},
    "Medical": {"clinic", "health", "lab", "medical", "patient", "prescription"},
    "Travel": {"booking", "departure", "flight", "hotel", "itinerary", "travel"},
    "Education": {"assignment", "course", "education", "lecture", "school", "student"},
    "Gaming": {"game", "league", "player", "pokemon", "rank"},
    "Housing": {"apartment", "lease", "property", "rent", "resident", "tenant"},
    "Insurance": {"coverage", "insured", "insurance", "policy", "premium"},
    "Recipes": {"bake", "ingredients", "recipe", "servings", "tablespoon", "teaspoon"},
    "Career": {"career", "employment", "interview", "recruiter", "resume", "salary"},
}
FILETYPE_CATEGORIES = {
    "Archives": {".7z", ".rar", ".tar.gz", ".tgz", ".zip"},
    "Software Installers": {".deb", ".dmg", ".exe", ".msi", ".pkg", ".rpm"},
    "Web Pages": {".htm", ".html"},
}
MAX_CANDIDATES = 16
INVARIANT_NAMES = {"news", "series", "species"}
NAME_ALIASES = {
    "invoice": "Invoices",
    "policy": "Policies",
    "receipt": "Receipts",
    "report": "Reports",
    "screenshot": "Screenshots",
}


@dataclass(frozen=True)
class WordStat:
    word: str
    count: int
    documents: int


@dataclass(frozen=True)
class DiscoveryCorpus:
    words: tuple[WordStat, ...]
    candidate_names: tuple[str, ...]
    candidate_reasons: tuple[str, ...] = ()
    omitted_candidates: int = 0


class FolderIndex:
    def __init__(self, folders: tuple[Path, ...]) -> None:
        self._start = {path: index for index, path in enumerate(folders)}
        self._end: dict[Path, int] = {}
        open_folders: list[Path] = []
        for index, path in enumerate(folders):
            while open_folders and open_folders[-1] != path.parent:
                self._end[open_folders.pop()] = index
            open_folders.append(path)
        self._end.update((path, len(folders)) for path in open_folders)
        self._positions: dict[str, list[int]] = {}
        for index, path in enumerate(folders):
            for variant in name_variants(path.name):
                self._positions.setdefault(variant, []).append(index)

    def reserves(self, parent: Path, variants: set[str]) -> bool:
        start, end = self._start[parent], self._end[parent]
        for variant in variants:
            positions = self._positions.get(variant, [])
            index = bisect_left(positions, start)
            if index < len(positions) and positions[index] < end:
                return True
        return any(
            variants & name_variants(ancestor.name)
            for ancestor in parent.parents
            if ancestor in self._start
        )


def build_corpus(
    evidence: list[FileEvidence],
    parent: Path,
    index: FolderIndex,
    configured_names: tuple[str, ...] = (),
    eligible: Callable[[str], bool] = lambda name: True,
    max_words: int = 50,
    max_candidates: int = MAX_CANDIDATES,
) -> DiscoveryCorpus:
    counts: Counter[str] = Counter()
    document_counts: Counter[str] = Counter()
    filename_phrases: Counter[str] = Counter()
    extensions: Counter[str] = Counter()

    for item in evidence:
        words = normalize_words(item.content)
        counts.update(words)
        document_counts.update(set(words))
        name_words = normalize_words(item.path.stem.replace("_", " ").replace("-", " "))
        filename_phrases.update(
            set(name_words)
            | {
                " ".join(pair)
                for pair in zip(name_words, name_words[1:], strict=False)
            }
        )
        name = item.path.name.casefold()
        extensions.update(
            [".tar.gz" if name.endswith(".tar.gz") else item.path.suffix.casefold()]
        )

    stats = tuple(
        WordStat(word, count, document_counts[word])
        for word, count in counts.most_common(max_words)
    )
    candidates: dict[str, str] = {}
    seen: set[str] = set()

    def add(name: str, reason: str) -> None:
        cleaned = " ".join(name.split()).strip(" -_")
        if not NAME_PATTERN.fullmatch(cleaned):
            return
        variants = name_variants(cleaned)
        if (
            variants & seen
            or not creatable(parent / cleaned)
            or not eligible(cleaned)
            or index.reserves(parent, variants)
        ):
            return
        seen.update(variants)
        candidates[cleaned] = reason

    for name in configured_names:
        add(name, "configured in .jfo.toml")

    categories = []
    for name, keywords in GENERAL_CATEGORIES.items():
        matches = [
            (word, document_counts[word])
            for word in keywords
            if document_counts[word] >= 2
        ]
        if matches:
            categories.append((name, *min(matches, key=lambda match: (-match[1], match[0]))))
    for name, word, documents in sorted(categories, key=lambda item: -item[2]):
        add(name, f"corpus term '{word}' appears in {documents} files")

    for name, suffixes in FILETYPE_CATEGORIES.items():
        matches = [(suffix, extensions[suffix]) for suffix in suffixes if extensions[suffix]]
        if sum(count for _, count in matches) >= 2:
            add(name, ", ".join(f"{count} {suffix}" for suffix, count in sorted(matches)))

    repeated = {phrase: count for phrase, count in filename_phrases.items() if count >= 2}
    bigram_counts: Counter[str] = Counter()
    for phrase, count in repeated.items():
        if " " in phrase:
            for word in phrase.split():
                bigram_counts[word] = max(bigram_counts[word], count)
    for phrase, count in sorted(
        repeated.items(),
        key=lambda item: (-item[1], -len(item[0].split()), item[0]),
    ):
        if bigram_counts[phrase] < count:
            add(NAME_ALIASES.get(phrase, phrase.title()), f"repeated in {count} filenames")

    return DiscoveryCorpus(
        words=stats,
        candidate_names=tuple(candidates)[:max_candidates],
        candidate_reasons=tuple(candidates.values())[:max_candidates],
        omitted_candidates=max(len(candidates) - max_candidates, 0),
    )


def normalize_words(text: str) -> list[str]:
    return [
        word
        for match in TOKEN_PATTERN.finditer(text)
        if (word := match.group(0).casefold()) not in STOP_WORDS
    ]


def name_variants(name: str) -> set[str]:
    key = name.casefold()
    variants = {key}
    if key in INVARIANT_NAMES:
        return variants
    if key.endswith("s") and not key.endswith(("ss", "us", "is")):
        variants.add(key[:-1])
    if key.endswith(("sses", "xes", "zes", "ches", "shes")):
        variants.add(key[:-2])
    if key.endswith("ies"):
        variants.add(key[:-3] + "y")
    return variants
