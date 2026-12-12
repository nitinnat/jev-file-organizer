import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .discovery import DiscoveryCorpus, FolderIndex, build_corpus
from .extraction import TextExtractor
from .folder_config import FolderGuidance, load_guidance, read_folder_config
from .models import (
    Decision,
    DecisionStatus,
    FileEvidence,
    FolderBatch,
    FolderOption,
    Hop,
    ProposedFolder,
)
from .privacy import PrivacyError, PrivacyPolicy
from .scanner import child_folders, creatable, scan

logger = logging.getLogger(__name__)

Selection = tuple[list[FolderBatch], list[Path], tuple[Path, ...]]
Progress = Callable[[int, int, str], None]
FLUSH_SECONDS = 30.0


class Classifier(Protocol):
    def classify(
        self,
        parent: Path,
        evidence: list[FileEvidence],
        destinations: list[FolderOption],
        threshold: float,
        guidance: FolderGuidance,
    ) -> list[Decision]: ...

    def discover(
        self,
        parent: Path,
        evidence: list[FileEvidence],
        corpus: DiscoveryCorpus,
        guidance: FolderGuidance,
        threshold: float,
        min_files: int,
    ) -> list[ProposedFolder]: ...


@dataclass(frozen=True)
class PlanningResult:
    decisions: list[Decision]
    proposed_folders: list[ProposedFolder]
    latency_seconds: float
    excluded_files: list[Path]
    omitted_candidates: int


def create_plan(
    root: Path,
    classifier: Classifier,
    extractor: TextExtractor,
    threshold: float,
    include_hidden: bool = False,
    privacy: PrivacyPolicy | None = None,
    selection: Selection | None = None,
) -> tuple[list[Decision], float]:
    result = create_intelligent_plan(
        root,
        classifier,
        extractor,
        threshold,
        include_hidden=include_hidden,
        privacy=privacy,
        selection=selection,
    )
    return result.decisions, result.latency_seconds


def create_intelligent_plan(
    root: Path,
    classifier: Classifier,
    extractor: TextExtractor,
    threshold: float,
    include_hidden: bool = False,
    discover_folders: bool = False,
    max_new_folders: int = 5,
    min_folder_files: int = 2,
    requested_folders: tuple[str, ...] = (),
    privacy: PrivacyPolicy | None = None,
    selection: Selection | None = None,
    on_progress: Progress = lambda done, total, phase: None,
) -> PlanningResult:
    started = flushed = time.perf_counter()
    all_proposed: list[ProposedFolder] = []
    outcomes: dict[Path, Decision] = {}
    routes: dict[Path, list[Hop]] = {}
    privacy = privacy or PrivacyPolicy()
    omitted_candidates = 0
    try:
        batches, excluded_files, folders = selection or select_batches(
            root,
            privacy,
            include_hidden=include_hidden,
            include_without_destinations=discover_folders or bool(requested_folders),
        )
        unextracted = {batch.parent: batch.files for batch in batches if batch.files}
        routed: dict[Path, list[FileEvidence]] = {}
        destinations = {batch.parent: batch.destinations for batch in batches}
        source_order = [path for files in unextracted.values() for path in files]
        done = 0

        index = FolderIndex(folders) if discover_folders else None
        # claim: 2026-10-03-complete-hierarchical-routing
        while unextracted or routed:
            parent = min(
                unextracted.keys() | routed.keys(),
                key=lambda path: (len(path.relative_to(root).parts), str(path)),
            )
            on_progress(done, len(source_order), "extract")
            evidence = [extractor.extract(path) for path in unextracted.pop(parent, ())]
            evidence += routed.pop(parent, [])
            on_progress(done, len(source_order), "classify")
            guidance = load_guidance(root, parent)
            # claim: 2026-09-23-explicit-folder-option
            requested = requested_folders if parent == root else ()
            child_paths = tuple(
                path
                for path in (
                    destinations[parent]
                    if parent in destinations
                    else child_folders(parent, include_hidden)
                )
                if not privacy.excludes(root, path)
            )
            existing = {path.name.casefold(): path for path in child_paths}
            destination_paths = (
                [existing[name.casefold()] for name in requested if name.casefold() in existing]
                if requested
                else list(child_paths)
            )
            options = [
                FolderOption(path=path, description=read_folder_config(path).description)
                for path in destination_paths
            ]
            proposed = []
            if requested and discover_folders and len(evidence) >= min_folder_files:
                proposed = [
                    ProposedFolder(
                        path=parent / name,
                        confidence=1.0,
                        supporting_files=(),
                        rationale="specified on command line",
                    )
                    for name in requested
                    if name.casefold() not in existing
                    and creatable(parent / name, include_hidden)
                    and not privacy.excludes(root, parent / name)
                ]
                options.extend(
                    FolderOption(
                        path=folder.path,
                        description=folder.rationale,
                        proposed=True,
                    )
                    for folder in proposed
                )
            elif discover_folders and len(evidence) >= min_folder_files:
                corpus = build_corpus(
                    evidence,
                    parent,
                    index,
                    guidance.candidate_names,
                    eligible=privacy.allows_child(root, parent),
                )
                omitted_candidates += corpus.omitted_candidates
                proposed = sorted(
                    classifier.discover(
                        parent,
                        evidence,
                        corpus,
                        guidance,
                        threshold,
                        min_folder_files,
                    ),
                    key=lambda folder: folder.confidence,
                    reverse=True,
                )[:max_new_folders]
                options.extend(
                    FolderOption(
                        path=folder.path,
                        description=folder.rationale,
                        proposed=True,
                    )
                    for folder in proposed
                )

            if options:
                batch_decisions = classify_with_cache(
                    classifier,
                    extractor,
                    parent,
                    evidence,
                    options,
                    threshold,
                    guidance,
                )
            else:
                batch_decisions = [
                    Decision(
                        source=item.path,
                        destination=None,
                        choice="none",
                        confidence=1.0,
                        status=DecisionStatus.NO_MATCH,
                        extraction=item.extraction,
                        detail="no existing or proposed destination folders",
                    )
                    for item in evidence
                ]

            supported = support_proposed_folders(
                proposed,
                batch_decisions,
                min_folder_files,
            )
            all_proposed.extend(supported)
            evidence_by_source = {item.path: item for item in evidence}
            done += len(evidence)
            for decision in batch_decisions:
                previous = outcomes.get(decision.source)
                if decision.status != DecisionStatus.MOVE or decision.destination is None:
                    if previous is None:
                        outcomes[decision.source] = decision
                    continue

                hop_confidence = decision.confidence
                if previous is not None and previous.status == DecisionStatus.MOVE:
                    decision.confidence = min(previous.confidence, decision.confidence)
                outcomes[decision.source] = decision
                routes.setdefault(decision.source, []).append(
                    Hop(
                        decision.destination.parent.relative_to(root).as_posix(),
                        hop_confidence,
                        decision.choice,
                        decision.probabilities,
                        decision.request_id,
                    )
                )

                next_parent = decision.destination.parent
                if next_parent in child_paths:
                    routed.setdefault(next_parent, []).append(evidence_by_source[decision.source])
                    done -= 1

            if time.perf_counter() - flushed >= FLUSH_SECONDS:
                extractor.flush()
                flushed = time.perf_counter()
        extractor.cache.reconcile()
        on_progress(done, len(source_order), "done")
    except PrivacyError:
        raise
    except BaseException:
        extractor.flush()
        raise
    extractor.flush()

    decisions = [outcomes[source] for source in source_order]
    for decision in decisions:
        if hops := routes.get(decision.source):
            decision.hops = hops
            decision.detail = format_route(hops)

    return PlanningResult(
        decisions=decisions,
        proposed_folders=all_proposed,
        latency_seconds=time.perf_counter() - started,
        excluded_files=excluded_files,
        omitted_candidates=omitted_candidates,
    )


def select_batches(
    root: Path,
    privacy: PrivacyPolicy,
    include_hidden: bool = False,
    include_without_destinations: bool = False,
) -> Selection:
    batches, folders = scan(
        root,
        include_hidden=include_hidden,
        include_without_destinations=include_without_destinations,
    )
    selected = []
    excluded: list[Path] = []
    for batch in batches:
        included = []
        for path in batch.files:
            (excluded if privacy.excludes(root, path) else included).append(path)
        selected.append(FolderBatch(batch.parent, tuple(included), batch.destinations))
    return selected, excluded, folders


def format_route(hops: list[Hop]) -> str:
    return " → ".join(f"{hop.folder} ({hop.confidence:.2f})" for hop in hops)


# claim: 2026-10-03-stable-classification-cache
def classify_with_cache(
    classifier: Classifier,
    extractor: TextExtractor,
    parent: Path,
    evidence: list[FileEvidence],
    options: list[FolderOption],
    threshold: float,
    guidance: FolderGuidance,
) -> list[Decision]:
    namespace = getattr(classifier, "cache_namespace", None)
    if not namespace:
        return classifier.classify(parent, evidence, options, threshold, guidance)

    payload = {
        "classifier": namespace,
        "destinations": [
            {
                "name": option.path.name,
                "description": option.description,
                "proposed": option.proposed,
            }
            for option in options
        ],
        "context": guidance.context,
        "rules": guidance.rules,
    }
    policy_key = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    decisions: dict[Path, Decision] = {}
    misses: list[FileEvidence] = []
    folder_ids = {f"folder_{index}": option for index, option in enumerate(options)}

    for item in evidence:
        record = extractor.cache.get_classification(item.path, policy_key)
        if record is None or record["choice"] not in folder_ids:
            misses.append(item)
            continue
        selected = folder_ids[record["choice"]]
        decisions[item.path] = Decision(
            source=item.path,
            destination=selected.path / item.path.name,
            choice=record["choice"],
            confidence=record["confidence"],
            status=(
                DecisionStatus.MOVE
                if record["confidence"] >= threshold
                else DecisionStatus.LOW_CONFIDENCE
            ),
            extraction=item.extraction,
            probabilities=record["probabilities"],
            request_id=record.get("request_id"),
        )

    fresh = classifier.classify(parent, misses, options, threshold, guidance) if misses else []
    for decision in fresh:
        extractor.cache.put_classification(
            decision.source,
            policy_key,
            {
                "choice": decision.choice,
                "confidence": decision.confidence,
                "probabilities": decision.probabilities,
                "request_id": decision.request_id,
            },
        )
        decisions[decision.source] = decision
    return [decisions[item.path] for item in evidence]


def support_proposed_folders(
    proposed: list[ProposedFolder],
    decisions: list[Decision],
    min_folder_files: int,
) -> list[ProposedFolder]:
    supported = []
    for folder in proposed:
        matches = tuple(
            decision.source
            for decision in decisions
            if decision.status == DecisionStatus.MOVE
            and decision.destination
            and decision.destination.parent == folder.path
        )
        if len(matches) >= min_folder_files:
            supported.append(
                ProposedFolder(
                    path=folder.path,
                    confidence=folder.confidence,
                    supporting_files=matches,
                    request_id=folder.request_id,
                    rationale=folder.rationale,
                )
            )
            continue
        for decision in decisions:
            if decision.destination and decision.destination.parent == folder.path:
                decision.destination = None
                decision.status = DecisionStatus.NO_MATCH
                decision.detail = (
                    f"proposed folder needs at least {min_folder_files} matching files"
                )
    return supported
