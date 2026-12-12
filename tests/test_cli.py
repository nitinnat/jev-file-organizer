import json
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import click
import pytest
from typer.main import get_command
from typer.testing import CliRunner

import jev_file_organizer.classifier as classifier_module
import jev_file_organizer.cli as cli
from jev_file_organizer import config
from jev_file_organizer.cli import app
from jev_file_organizer.extraction import TextExtractor
from jev_file_organizer.folder_config import FolderGuidance
from jev_file_organizer.models import Decision, DecisionStatus, FileEvidence, FolderOption
from jev_file_organizer.organizer import create_plan

runner = CliRunner()


def test_cli_import_defers_document_and_model_dependencies() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; import jev_file_organizer.cli; "
                "print('markitdown' in sys.modules, 'onnxruntime' in sys.modules, "
                "'typesafe_sdk' in sys.modules)"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    assert result.stdout.strip() == "False False False"


def test_version_is_available_without_configuration() -> None:
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert click.unstyle(result.stdout).strip() == version("jev-file-organizer")


def test_doctor_reports_missing_credentials(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    result = runner.invoke(app, ["doctor", "--path", str(tmp_path)])

    assert result.exit_code == 1
    assert "missing; run jfo configure" in result.stdout


def test_doctor_rejects_symlinked_credentials_without_traceback(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    path = config.config_path()
    path.parent.mkdir(parents=True)
    (tmp_path / "elsewhere.json").write_text('{"typesafe_api_key": "x"}', encoding="utf-8")
    path.symlink_to(tmp_path / "elsewhere.json")

    result = runner.invoke(app, ["doctor", "--path", str(tmp_path)])

    assert result.exit_code == 2
    output = " ".join(click.unstyle(result.output).replace("│", "").split())
    assert "refusing API key file" in output


def test_help_shows_intelligent_default_opt_out() -> None:
    command = get_command(app)
    option = next(param for param in command.params if param.name == "discover_folders")

    assert "--discover-folders" in option.opts
    assert "--existing-folders-only" in option.secondary_opts


def test_folders_option_builds_a_plan_with_requested_names(monkeypatch) -> None:
    captured = {}

    def fake_run(*args) -> None:
        captured["requested_folders"] = args[-1]

    monkeypatch.setattr(cli, "run", fake_run)

    result = runner.invoke(app, ["-f", "Work Reports, Travel", "-f", "Medical"])

    assert result.exit_code == 0
    assert captured["requested_folders"] == ("Work Reports", "Travel", "Medical")


def test_help_exposes_folder_shortcut() -> None:
    command = get_command(app)
    option = next(param for param in command.params if param.name == "folders")

    assert "--folders" in option.opts
    assert "-f" in option.opts


def test_candidates_explains_file_type_source_without_api(tmp_path: Path) -> None:
    (tmp_path / "one.dmg").write_bytes(b"")
    (tmp_path / "two.dmg").write_bytes(b"")

    result = runner.invoke(app, ["candidates", str(tmp_path)])

    assert result.exit_code == 0
    assert "Software Installers" in result.stdout
    assert "2 .dmg" in result.stdout
    assert "no Jev request was made" in result.stdout


def test_evaluation_threshold_parser_includes_selected_threshold() -> None:
    assert cli.parse_thresholds("0.70, 0.90", 0.8) == (0.7, 0.8, 0.9)


class FinanceTaxesClassifier:
    cache_namespace = "finance-taxes"

    def __init__(self) -> None:
        self.confidences = {"Finance": 0.95, "Taxes": 0.75}
        self.seen: list[str] = []

    def classify(
        self,
        parent: Path,
        evidence: list[FileEvidence],
        destinations: list[FolderOption],
        threshold: float,
        guidance: FolderGuidance,
    ) -> list[Decision]:
        option = destinations[0]
        confidence = self.confidences[option.path.name]
        self.seen.extend(item.path.name for item in evidence)
        return [
            Decision(
                item.path,
                option.path / item.path.name,
                "folder_0",
                confidence,
                DecisionStatus.MOVE if confidence >= threshold else DecisionStatus.LOW_CONFIDENCE,
                item.extraction,
                probabilities={option.path.name: confidence},
                request_id=f"req-{option.path.name}",
            )
            for item in evidence
        ]

    def close(self) -> None:
        pass


@pytest.fixture
def labeled_folder(
    tmp_path: Path, monkeypatch
) -> tuple[Path, Path, list[tuple], FinanceTaxesClassifier]:
    root = tmp_path / "sample"
    (root / "Finance" / "Taxes").mkdir(parents=True)
    (root / "invoice.txt").write_text("tax invoice", encoding="utf-8")
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")
    created = []
    classifier = FinanceTaxesClassifier()

    def build(*args) -> FinanceTaxesClassifier:
        created.append(args)
        return classifier

    monkeypatch.setattr(classifier_module, "JevClassifier", build)
    return root, tmp_path / "manifest.json", created, classifier


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        (None, "cannot read manifest"),
        ("{not json", "cannot read manifest"),
        ('{"labels": {}}', "needs an \"expected\" object"),
        ('{"expected": {}}', "unlabeled=['invoice.txt']"),
        (
            '{"expected": {"invoice.txt": null, "invoice.txt": null}}',
            "manifest repeats keys: ['invoice.txt']",
        ),
        (
            '{"expected": {"invoice.txt": null, "./invoice.txt": null}}',
            "manifest labels a file more than once: ['invoice.txt']",
        ),
    ],
)
def test_evaluate_rejects_bad_manifest_before_classifying(
    labeled_folder, contents: str | None, message: str
) -> None:
    root, manifest, created, _ = labeled_folder
    if contents is not None:
        manifest.write_text(contents, encoding="utf-8")

    result = runner.invoke(app, ["evaluate", str(root), "--manifest", str(manifest)])

    assert result.exit_code == 2
    assert message in " ".join(click.unstyle(result.output).replace("│", "").split())
    assert created == []


def test_evaluate_scores_partial_routes_and_records_run(labeled_folder) -> None:
    root, manifest, _, _ = labeled_folder
    manifest.write_text(json.dumps({"expected": {"invoice.txt": "Finance/"}}), encoding="utf-8")
    report = manifest.parent / "report.json"
    arguments = [
        "evaluate",
        str(root),
        "-m",
        str(manifest),
        "-t",
        "0.8",
        "--thresholds",
        "0.70,0.80",
        "--report",
        str(report),
    ]

    cold = runner.invoke(app, arguments)
    cold_run = json.loads(report.read_text(encoding="utf-8"))["run"]
    warm = runner.invoke(app, arguments)
    payload = json.loads(report.read_text(encoding="utf-8"))

    assert cold.exit_code == warm.exit_code == 0
    curve = payload["analysis"]["thresholds"]
    assert (curve["0.7"]["predicted_moves"], curve["0.7"]["correct_moves"]) == (1, 0)
    assert (curve["0.8"]["predicted_moves"], curve["0.8"]["correct_moves"]) == (1, 1)
    assert payload["metrics"]["correct"] == 1
    assert payload["decisions"][0]["destination"] == "Finance/invoice.txt"
    assert payload["decisions"][0]["status"] == "move"
    assert payload["run"]["model"] == "jev-latest"
    assert (cold_run["classification_cache_hits"], cold_run["latency_cached"]) == (0, False)
    assert (payload["run"]["classification_cache_hits"], payload["run"]["latency_cached"]) == (
        2,
        True,
    )


@pytest.mark.parametrize(
    ("finance", "taxes", "status", "destination", "confidence"),
    [
        (0.95, 0.75, "move", "Finance/invoice.txt", 0.95),
        (0.75, 0.95, "low_confidence", "Finance/invoice.txt", 0.75),
    ],
)
def test_evaluate_report_decision_matches_a_real_run_at_threshold(
    labeled_folder,
    finance: float,
    taxes: float,
    status: str,
    destination: str,
    confidence: float,
) -> None:
    root, manifest, _, classifier = labeled_folder
    classifier.confidences = {"Finance": finance, "Taxes": taxes}
    manifest.write_text(json.dumps({"expected": {"invoice.txt": None}}), encoding="utf-8")
    report = manifest.parent / "report.json"

    result = runner.invoke(
        app, ["evaluate", str(root), "-m", str(manifest), "-t", "0.8", "--report", str(report)]
    )
    reported = json.loads(report.read_text(encoding="utf-8"))["decisions"][0]
    real = create_plan(root, classifier, TextExtractor(root, cache_enabled=False), 0.8)[0][0]
    assert (reported["request_id"], reported["probabilities"]) == (
        real.request_id,
        real.probabilities,
    )

    assert result.exit_code == 0
    assert (reported["status"], reported["destination"], reported["confidence"]) == (
        status,
        destination,
        confidence,
    )
    assert (real.status.value, str(real.destination.relative_to(root)), real.confidence) == (
        status,
        destination,
        confidence,
    )
    assert reported["detail"] == f"Finance ({confidence:.2f})"


def test_evaluate_classifies_only_the_validated_files(labeled_folder, monkeypatch) -> None:
    root, manifest, _, classifier = labeled_folder
    manifest.write_text(json.dumps({"expected": {"invoice.txt": "Finance"}}), encoding="utf-8")

    def build_after_new_file(*args) -> FinanceTaxesClassifier:
        (root / "unlabeled.txt").write_text("arrived late", encoding="utf-8")
        return classifier

    monkeypatch.setattr(classifier_module, "JevClassifier", build_after_new_file)

    result = runner.invoke(app, ["evaluate", str(root), "-m", str(manifest)])

    assert result.exit_code == 0
    assert set(classifier.seen) == {"invoice.txt"}


def test_undo_reports_legacy_in_tree_plans(tmp_path: Path) -> None:
    (tmp_path / ".jfo" / "plans").mkdir(parents=True)

    result = runner.invoke(app, ["undo", "--path", str(tmp_path)])

    assert "Legacy in-tree plans" in result.stdout
    assert "no applied plans found" in result.stdout
