import os
from pathlib import Path

import pytest

from jev_file_organizer.discovery import DiscoveryCorpus, FolderIndex, build_corpus, name_variants
from jev_file_organizer.extraction import TextExtractor
from jev_file_organizer.folder_config import FolderGuidance
from jev_file_organizer.models import (
    Decision,
    DecisionStatus,
    FileEvidence,
    FolderOption,
    ProposedFolder,
)
from jev_file_organizer.organizer import create_intelligent_plan


def test_corpus_sends_counts_and_builds_candidate_names(tmp_path: Path) -> None:
    evidence = [
        FileEvidence(
            tmp_path / "vendor-invoice.txt",
            "invoice payment vendor invoice total",
            "markitdown",
        ),
        FileEvidence(
            tmp_path / "software-invoice.txt",
            "software invoice payment total",
            "markitdown",
        ),
    ]

    corpus = build_corpus(
        evidence,
        tmp_path,
        FolderIndex((tmp_path,)),
        configured_names=("Vendor Bills",),
    )

    invoice = next(stat for stat in corpus.words if stat.word == "invoice")
    assert invoice.count == 3
    assert invoice.documents == 2
    assert corpus.candidate_names[0] == "Vendor Bills"
    assert "Invoices" in corpus.candidate_names
    assert "Finance" in corpus.candidate_names
    assert "Receipts" in corpus.candidate_names


def test_candidate_names_prefer_repeated_groups_and_supported_file_types(
    tmp_path: Path,
) -> None:
    evidence = [
        FileEvidence(tmp_path / "Screenshot 1.png", "Screenshot 1.png", "markitdown"),
        FileEvidence(tmp_path / "Screenshot 2.png", "Screenshot 2.png", "markitdown"),
        FileEvidence(tmp_path / "tool-one.dmg", "tool-one.dmg", "filename_unsupported"),
        FileEvidence(tmp_path / "tool-two.dmg", "tool-two.dmg", "filename_unsupported"),
    ]

    corpus = build_corpus(evidence, tmp_path, FolderIndex((tmp_path,)))

    assert "Screenshots" in corpus.candidate_names
    assert "Software Installers" in corpus.candidate_names
    assert "Screenshot" not in corpus.candidate_names
    index = corpus.candidate_names.index("Software Installers")
    assert corpus.candidate_reasons[index] == "2 .dmg"


def test_existing_folder_names_are_not_proposed(tmp_path: Path) -> None:
    corpus = build_corpus(
        [FileEvidence(tmp_path / "invoice.txt", "invoice payment", "markitdown")],
        tmp_path,
        FolderIndex((tmp_path, tmp_path / "Finance")),
    )

    assert "Finance" not in corpus.candidate_names


def test_repeated_words_in_one_filename_count_as_one_file(tmp_path: Path) -> None:
    corpus = build_corpus(
        [
            FileEvidence(
                tmp_path / "quarterly-financial-review-quarterly-financial-review.txt",
                "unrelated",
                "markitdown",
            )
        ],
        tmp_path,
        FolderIndex((tmp_path,)),
    )

    assert "Quarterly" not in corpus.candidate_names
    assert "Financial Review" not in corpus.candidate_names


class DiscoveryClassifier:
    def discover(
        self,
        parent: Path,
        evidence: list[FileEvidence],
        corpus: DiscoveryCorpus,
        guidance: FolderGuidance,
        threshold: float,
        min_files: int,
    ) -> list[ProposedFolder]:
        return [ProposedFolder(parent / "Finance", 0.91, (), "discovery-request")]

    def classify(
        self,
        parent: Path,
        evidence: list[FileEvidence],
        destinations: list[FolderOption],
        threshold: float,
        guidance: FolderGuidance,
    ) -> list[Decision]:
        finance = next(option.path for option in destinations if option.path.name == "Finance")
        return [
            Decision(
                source=item.path,
                destination=finance / item.path.name,
                choice="folder_0",
                confidence=0.9,
                status=DecisionStatus.MOVE,
                extraction=item.extraction,
            )
            for item in evidence
        ]


def test_discovery_requires_validation_and_file_support(tmp_path: Path) -> None:
    (tmp_path / "invoice-one.txt").write_text("invoice payment", encoding="utf-8")
    (tmp_path / "invoice-two.txt").write_text("invoice total", encoding="utf-8")

    result = create_intelligent_plan(
        tmp_path,
        DiscoveryClassifier(),
        TextExtractor(tmp_path, cache_enabled=False),
        threshold=0.7,
        discover_folders=True,
        min_folder_files=2,
    )

    assert len(result.proposed_folders) == 1
    assert result.proposed_folders[0].path == tmp_path / "Finance"
    assert len(result.proposed_folders[0].supporting_files) == 2
    assert all(decision.status == DecisionStatus.MOVE for decision in result.decisions)


class RequestedFolderClassifier(DiscoveryClassifier):
    def discover(
        self,
        parent: Path,
        evidence: list[FileEvidence],
        corpus: DiscoveryCorpus,
        guidance: FolderGuidance,
        threshold: float,
        min_files: int,
    ) -> list[ProposedFolder]:
        raise AssertionError("explicit folder names must bypass automatic discovery")

    def classify(
        self,
        parent: Path,
        evidence: list[FileEvidence],
        destinations: list[FolderOption],
        threshold: float,
        guidance: FolderGuidance,
    ) -> list[Decision]:
        assert [option.path.name for option in destinations] == ["Finance", "Travel"]
        finance = destinations[0].path
        return [
            Decision(
                source=item.path,
                destination=finance / item.path.name,
                choice="folder_0",
                confidence=0.9,
                status=DecisionStatus.MOVE,
                extraction=item.extraction,
            )
            for item in evidence
        ]


def test_requested_folders_are_the_root_destination_allowlist(tmp_path: Path) -> None:
    (tmp_path / "Unrelated").mkdir()
    (tmp_path / "invoice-one.txt").write_text("invoice payment", encoding="utf-8")
    (tmp_path / "invoice-two.txt").write_text("invoice total", encoding="utf-8")

    result = create_intelligent_plan(
        tmp_path,
        RequestedFolderClassifier(),
        TextExtractor(tmp_path, cache_enabled=False),
        threshold=0.7,
        discover_folders=True,
        requested_folders=("Finance", "Travel"),
    )

    assert [folder.path.name for folder in result.proposed_folders] == ["Finance"]
    assert result.proposed_folders[0].rationale == "specified on command line"
    assert all(decision.destination.parent.name == "Finance" for decision in result.decisions)


def test_requested_folders_respect_existing_folders_only(tmp_path: Path) -> None:
    (tmp_path / "invoice-one.txt").write_text("invoice payment", encoding="utf-8")
    (tmp_path / "invoice-two.txt").write_text("invoice total", encoding="utf-8")

    result = create_intelligent_plan(
        tmp_path,
        RequestedFolderClassifier(),
        TextExtractor(tmp_path, cache_enabled=False),
        threshold=0.7,
        discover_folders=False,
        requested_folders=("Finance",),
    )

    assert result.proposed_folders == []
    assert all(decision.status == DecisionStatus.NO_MATCH for decision in result.decisions)


def test_candidate_cap_keeps_content_categories_over_filename_noise(tmp_path: Path) -> None:
    contents = ["clinic patient lab", "clinic patient", "flight hotel", "flight itinerary"]
    evidence = [
        FileEvidence(tmp_path / f"dana-okafor-img-{index}.txt", content, "markitdown")
        for index, content in enumerate(contents)
    ]

    index = FolderIndex((tmp_path,))
    capped = build_corpus(evidence, tmp_path, index, max_candidates=2)
    uncapped = build_corpus(evidence, tmp_path, index)

    assert capped.candidate_names == ("Medical", "Travel")
    assert capped.omitted_candidates == 1
    assert uncapped.candidate_names == ("Medical", "Travel", "Dana Okafor")
    assert uncapped.omitted_candidates == 0


class RecordingClassifier:
    def __init__(self) -> None:
        self.candidates: dict[Path, tuple[str, ...]] = {}

    def discover(
        self,
        parent: Path,
        evidence: list[FileEvidence],
        corpus: DiscoveryCorpus,
        guidance: FolderGuidance,
        threshold: float,
        min_files: int,
    ) -> list[ProposedFolder]:
        self.candidates[parent] = corpus.candidate_names
        return [ProposedFolder(parent / name, 0.9, ()) for name in corpus.candidate_names]

    def classify(
        self,
        parent: Path,
        evidence: list[FileEvidence],
        destinations: list[FolderOption],
        threshold: float,
        guidance: FolderGuidance,
    ) -> list[Decision]:
        decisions = []
        for item in evidence:
            destination = next(
                (
                    option.path
                    for option in destinations
                    if name_variants(option.path.name) & set(item.content.split())
                ),
                None,
            )
            decisions.append(
                Decision(
                    source=item.path,
                    destination=destination / item.path.name if destination else None,
                    choice="folder_0" if destination else "none",
                    confidence=0.9,
                    status=DecisionStatus.MOVE if destination else DecisionStatus.NO_MATCH,
                    extraction=item.extraction,
                )
            )
        return decisions


def write_files(folder: Path, names: list[str], content: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_text(content, encoding="utf-8")


def test_candidates_never_repeat_parent_ancestors_or_existing_folders(tmp_path: Path) -> None:
    receipts = "receipt merchant total"
    write_files(tmp_path / "Finance" / "Receipts", ["receipt-a.txt", "receipt-b.txt"], receipts)
    write_files(tmp_path, ["receipt-c.txt", "receipt-d.txt"], receipts)
    write_files(tmp_path / "Recipes", ["recipe-soup.txt", "recipe-bread.txt"], "recipe bake")
    write_files(
        tmp_path / "Finance" / "Taxes" / "2025",
        ["taxes-w2.txt", "taxes-1099.txt"],
        "tax withholding",
    )
    classifier = RecordingClassifier()

    create_intelligent_plan(
        tmp_path,
        classifier,
        TextExtractor(tmp_path, cache_enabled=False),
        threshold=0.7,
        discover_folders=True,
    )

    sent = classifier.candidates
    assert not {"Receipts", "Receipt"} & set(sent[tmp_path / "Finance" / "Receipts"])
    assert not {"Receipts", "Receipt"} & set(sent[tmp_path])
    assert not {"Recipes", "Recipe"} & set(sent[tmp_path / "Recipes"])
    assert not {"Taxes", "Tax"} & set(sent[tmp_path / "Finance" / "Taxes" / "2025"])


def test_replanning_an_organized_tree_proposes_and_moves_nothing(tmp_path: Path) -> None:
    write_files(tmp_path, ["recipe-soup.txt", "recipe-bread.txt"], "recipe ingredients")
    write_files(tmp_path, ["receipt-cafe.txt", "receipt-books.txt"], "receipt merchant total")
    extractor = TextExtractor(tmp_path, cache_enabled=False)

    first = create_intelligent_plan(
        tmp_path, RecordingClassifier(), extractor, threshold=0.7, discover_folders=True
    )
    for folder in first.proposed_folders:
        folder.path.mkdir()
    for decision in first.decisions:
        decision.source.rename(decision.destination)
    second = create_intelligent_plan(
        tmp_path, RecordingClassifier(), extractor, threshold=0.7, discover_folders=True
    )

    assert {folder.path.name for folder in first.proposed_folders} == {"Recipes", "Receipts"}
    assert second.proposed_folders == []
    assert all(decision.status == DecisionStatus.NO_MATCH for decision in second.decisions)


def test_proposed_folders_skip_existing_files_and_ignored_names(tmp_path: Path) -> None:
    write_files(tmp_path, ["travel-one.txt", "travel-two.txt"], ".jfo finance travel")
    (tmp_path / "Finance").write_text(".jfo finance travel", encoding="utf-8")

    result = create_intelligent_plan(
        tmp_path,
        RecordingClassifier(),
        TextExtractor(tmp_path, cache_enabled=False),
        threshold=0.7,
        discover_folders=True,
        requested_folders=(".jfo", "Finance", "Travel"),
    )

    assert [folder.path.name for folder in result.proposed_folders] == ["Travel"]


def test_similar_folder_names_do_not_block_candidates(tmp_path: Path) -> None:
    (tmp_path / "Travel" / "Plans").mkdir(parents=True)
    write_files(tmp_path / "Travel", ["planes-one.txt", "planes-two.txt"], "boarding")
    classifier = RecordingClassifier()

    create_intelligent_plan(
        tmp_path,
        classifier,
        TextExtractor(tmp_path, cache_enabled=False),
        threshold=0.7,
        discover_folders=True,
    )

    assert "Planes" in classifier.candidates[tmp_path / "Travel"]


def test_folders_in_unrelated_branches_do_not_block_candidates(tmp_path: Path) -> None:
    (tmp_path / "ProjectA" / "Docs").mkdir(parents=True)
    write_files(tmp_path / "ProjectB", ["docs-one.txt", "docs-two.txt"], "overview")
    classifier = RecordingClassifier()

    create_intelligent_plan(
        tmp_path,
        classifier,
        TextExtractor(tmp_path, cache_enabled=False),
        threshold=0.7,
        discover_folders=True,
    )

    assert "Docs" in classifier.candidates[tmp_path / "ProjectB"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize(("discover_folders", "planned"), [(False, 0), (True, 2)])
def test_unreadable_sibling_folder_does_not_abort_planning(
    tmp_path: Path, discover_folders: bool, planned: int
) -> None:
    write_files(tmp_path / "Inbox", ["receipt-one.txt", "receipt-two.txt"], "receipt total")
    (tmp_path / "Locked").mkdir(mode=0)

    result = create_intelligent_plan(
        tmp_path,
        RecordingClassifier(),
        TextExtractor(tmp_path, cache_enabled=False),
        threshold=0.7,
        discover_folders=discover_folders,
    )

    assert len(result.decisions) == planned


def test_unavailable_names_do_not_use_candidate_slots(tmp_path: Path) -> None:
    configured = tuple(f"Name{index:02}" for index in range(16))
    for name in configured:
        (tmp_path / name).write_text("", encoding="utf-8")
    evidence = [
        FileEvidence(tmp_path / f"{letter}.txt", "course lecture", "markitdown")
        for letter in "ab"
    ]

    corpus = build_corpus(evidence, tmp_path, FolderIndex((tmp_path,)), configured)

    assert corpus.candidate_names == ("Education",)
    assert corpus.omitted_candidates == 0


@pytest.mark.parametrize(
    ("folder", "candidate", "blocked"),
    [
        ("Cases", "Case", True),
        ("House", "Houses", True),
        ("Policy", "Policies", True),
        ("Boxes", "Box", True),
        ("Glasses", "Glass", True),
        ("Taxes", "Tax", True),
        ("Recipes", "Recipe", True),
        ("Plans", "Planes", False),
        ("News", "New", False),
        ("Notes", "Not", False),
    ],
)
def test_singular_and_plural_folder_names_match(
    tmp_path: Path, folder: str, candidate: str, blocked: bool
) -> None:
    corpus = build_corpus(
        [],
        tmp_path,
        FolderIndex((tmp_path, tmp_path / folder)),
        configured_names=(candidate,),
    )

    assert (candidate not in corpus.candidate_names) == blocked


def test_ancestor_folder_blocks_its_singular_name(tmp_path: Path) -> None:
    parent = tmp_path / "Cases" / "2025"
    evidence = [FileEvidence(parent / f"case-{index}.txt", "", "markitdown") for index in (1, 2)]

    corpus = build_corpus(evidence, parent, FolderIndex((tmp_path, tmp_path / "Cases", parent)))

    assert "Case" not in corpus.candidate_names


def test_requested_folders_skip_symlinks_and_ignored_files(tmp_path: Path) -> None:
    write_files(tmp_path, ["travel-one.txt", "travel-two.txt"], ".jfo.toml archive travel")
    (tmp_path / "Archive").symlink_to(tmp_path / "missing")

    result = create_intelligent_plan(
        tmp_path,
        RecordingClassifier(),
        TextExtractor(tmp_path, cache_enabled=False),
        threshold=0.7,
        include_hidden=True,
        discover_folders=True,
        requested_folders=(".jfo.toml", "Archive", "Travel"),
    )

    assert [folder.path.name for folder in result.proposed_folders] == ["Travel"]


def test_tied_category_terms_pick_a_stable_reason(tmp_path: Path) -> None:
    evidence = [
        FileEvidence(tmp_path / f"{letter}.txt", "flight booking", "markitdown")
        for letter in "ab"
    ]

    corpus = build_corpus(evidence, tmp_path, FolderIndex((tmp_path,)))

    assert corpus.candidate_reasons[corpus.candidate_names.index("Travel")] == (
        "corpus term 'booking' appears in 2 files"
    )
