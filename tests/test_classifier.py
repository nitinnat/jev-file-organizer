import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from jev_file_organizer.classifier import JevClassifier
from jev_file_organizer.discovery import DiscoveryCorpus, WordStat
from jev_file_organizer.folder_config import FolderGuidance
from jev_file_organizer.models import DecisionStatus, FileEvidence, FolderOption
from jev_file_organizer.privacy import PrivacyPolicy


class FakeDiscoveryClient:
    def __init__(self) -> None:
        self.state = None

    def system_one(self, state, questions):
        self.state = state
        probabilities = (0.91, 0.42)
        return SimpleNamespace(
            nouls={
                key: SimpleNamespace(noul=probabilities[index])
                for index, key in enumerate(questions)
            },
            request_id="request-123",
        )


def test_jev_discovery_receives_word_and_document_counts(tmp_path: Path) -> None:
    client = FakeDiscoveryClient()
    classifier = JevClassifier.__new__(JevClassifier)
    classifier._client = client
    evidence = [
        FileEvidence(tmp_path / "invoice.txt", "invoice payment", "markitdown")
    ]
    corpus = DiscoveryCorpus(
        words=(WordStat("invoice", 7, 3), WordStat("payment", 4, 2)),
        candidate_names=("Finance", "Travel"),
    )

    proposed = classifier.discover(
        tmp_path,
        evidence,
        corpus,
        FolderGuidance(context=("Business records",), rules=("Group invoices",)),
        threshold=0.7,
        min_files=2,
    )

    assert client.state["word_counts"] == [
        {"word": "invoice", "count": 7, "documents": 3},
        {"word": "payment", "count": 4, "documents": 2},
    ]
    assert client.state["candidate_folders"] == ["Finance", "Travel"]
    assert client.state["candidate_sources"] == []
    assert client.state["organization_rules"] == ["Group invoices"]
    assert [folder.path.name for folder in proposed] == ["Finance"]
    assert proposed[0].confidence == 0.91


def test_jev_discovery_samples_at_most_200_files_round_robin_by_type(tmp_path: Path) -> None:
    txts = [f"a-{index:04}.txt" for index in range(9_990)]
    pdfs = [f"b-{index:03}.pdf" for index in range(10)]
    evidence = [
        FileEvidence(tmp_path / name, f"sample for {name}", "markitdown")
        for name in reversed(txts + pdfs)
    ]
    corpus = DiscoveryCorpus(words=(WordStat("sample", 10_000, 10_000),), candidate_names=("Docs",))
    states = []
    for items in (evidence, evidence[::-1]):
        client = FakeDiscoveryClient()
        classifier = JevClassifier.__new__(JevClassifier)
        classifier._client = client
        classifier.discover(tmp_path, items, corpus, FolderGuidance(), threshold=0.7, min_files=2)
        states.append(client.state)

    expected = [name for pair in zip(txts[:10], pdfs, strict=True) for name in pair] + txts[10:190]
    assert [item["filename"] for item in states[0]["files"]] == expected
    assert states[0]["files"][1] == {"filename": "b-000.pdf", "sample": "sample for b-000.pdf"}
    assert states[1] == states[0]
    assert states[0]["file_count"] == 10_000
    assert states[0]["word_counts"] == [{"word": "sample", "count": 10_000, "documents": 10_000}]


def test_jev_discovery_keeps_small_folder_samples_in_input_order(tmp_path: Path) -> None:
    client = FakeDiscoveryClient()
    classifier = JevClassifier.__new__(JevClassifier)
    classifier._client = client
    names = ["b.txt", "a.txt", "c.pdf"]
    evidence = [FileEvidence(tmp_path / name, name, "markitdown") for name in names]
    corpus = DiscoveryCorpus(words=(), candidate_names=("Docs",))

    classifier.discover(tmp_path, evidence, corpus, FolderGuidance(), threshold=0.7, min_files=2)

    assert client.state["files"] == [{"filename": name, "sample": name} for name in names]


class FakeClassificationClient:
    def system_one(self, state, questions):
        values = (
            {"folder_0": 0.18, "folder_1": 0.92}
            if state["file"]["filename"] == "invoice.pdf"
            else {"folder_0": 0.41, "folder_1": 0.24}
        )
        return SimpleNamespace(
            nouls={key: SimpleNamespace(noul=values[key]) for key in questions},
            request_id="classification-123",
        )


def test_jev_classification_uses_independent_folder_fit_probabilities(
    tmp_path: Path,
) -> None:
    classifier = JevClassifier("test-key", "jev-test")
    classifier._client = FakeClassificationClient()
    evidence = [
        FileEvidence(tmp_path / "invoice.pdf", "invoice total", "markitdown"),
        FileEvidence(tmp_path / "notes.txt", "miscellaneous", "markitdown"),
    ]
    destinations = [
        FolderOption(tmp_path / "Travel"),
        FolderOption(tmp_path / "Finance"),
    ]

    decisions = classifier.classify(
        tmp_path,
        evidence,
        destinations,
        0.7,
        FolderGuidance(),
    )

    assert decisions[0].destination == tmp_path / "Finance" / "invoice.pdf"
    assert decisions[0].confidence == 0.92
    assert decisions[0].status == DecisionStatus.MOVE
    assert decisions[1].confidence == 0.41
    assert decisions[1].status == DecisionStatus.LOW_CONFIDENCE


class SlowClient:
    def __init__(self) -> None:
        self.threads: set[threading.Thread] = set()

    def system_one(self, state, questions):
        self.threads.add(threading.current_thread())
        index = int(state["file"]["filename"].removesuffix(".txt"))
        time.sleep(0.01 * (8 - index))
        fit = {"folder_0": index / 10, "folder_1": 1 - index / 10}
        return SimpleNamespace(
            nouls={key: SimpleNamespace(noul=fit[key]) for key in questions},
            request_id=f"request-{index}",
        )


def classify_files(classifier: JevClassifier, tmp_path: Path, files: int = 8):
    return classifier.classify(
        tmp_path,
        [FileEvidence(tmp_path / f"{index}.txt", "text", "markitdown") for index in range(files)],
        [FolderOption(tmp_path / "Travel"), FolderOption(tmp_path / "Finance")],
        0.7,
    )


def classify_slowly(tmp_path: Path, concurrency: int, privacy: PrivacyPolicy | None = None):
    classifier = JevClassifier("test-key", "jev-test", privacy, concurrency)
    classifier._client = client = SlowClient()
    return classify_files(classifier, tmp_path), client


def test_concurrent_classification_matches_sequential_decisions(tmp_path: Path) -> None:
    sequential, _ = classify_slowly(tmp_path, 1)
    concurrent, _ = classify_slowly(tmp_path, 4)

    assert concurrent == sequential
    assert [decision.request_id for decision in concurrent] == [
        f"request-{index}" for index in range(8)
    ]


def test_concurrent_classification_redacts_on_the_main_thread(tmp_path: Path, monkeypatch) -> None:
    sanitizing: set[threading.Thread] = set()
    sanitize = PrivacyPolicy.sanitize

    def recording_sanitize(self, value):
        sanitizing.add(threading.current_thread())
        return sanitize(self, value)

    monkeypatch.setattr(PrivacyPolicy, "sanitize", recording_sanitize)

    _, client = classify_slowly(tmp_path, 4, PrivacyPolicy(redact_patterns=("secret",)))

    assert sanitizing == {threading.main_thread()}
    assert threading.main_thread() not in client.threads


class BlockedFirstClient:
    def __init__(self, files: int, fail_second: bool = False) -> None:
        self.files = files
        self.fail_second = fail_second
        self.release = threading.Event()
        self.finished = threading.Event()
        self.started: list[int] = []
        self.started_after_close: list[int] = []
        self.closed = False
        self.released_in_time = False

    def system_one(self, state, questions):
        index = int(state["file"]["filename"].removesuffix(".txt"))
        self.started.append(index)
        if self.closed:
            self.started_after_close.append(index)
        if index == 0:
            self.released_in_time = self.release.wait(timeout=5)
            self.finished.set()
        elif index == 1 and self.fail_second:
            raise RuntimeError("Jev unavailable")
        elif index == self.files - 1:
            self.release.set()
        return SimpleNamespace(
            nouls={key: SimpleNamespace(noul=0.9) for key in questions},
            request_id=f"request-{index}",
        )

    def close(self) -> None:
        self.closed = True


def test_slow_request_does_not_block_later_requests(tmp_path: Path) -> None:
    classifier = JevClassifier("test-key", "jev-test", concurrency=2)
    classifier._client = client = BlockedFirstClient(files=8)

    decisions = classify_files(classifier, tmp_path)

    assert client.released_in_time
    assert [decision.request_id for decision in decisions] == [
        f"request-{index}" for index in range(8)
    ]


def test_failed_request_surfaces_while_an_earlier_one_is_in_flight(tmp_path: Path) -> None:
    classifier = JevClassifier("test-key", "jev-test", concurrency=2)
    classifier._client = client = BlockedFirstClient(files=8, fail_second=True)

    with pytest.raises(RuntimeError):
        classify_files(classifier, tmp_path)
    blocked_when_raised = not client.finished.is_set()
    classifier.close()
    client.release.set()
    client.finished.wait(timeout=5)

    assert blocked_when_raised
    assert sorted(client.started) == [0, 1]
    assert client.started_after_close == []
