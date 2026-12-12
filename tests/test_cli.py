import inspect
import json
import shlex
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import click
import httpx2
import pytest
from click.testing import _NamedTextIOWrapper
from rich.console import Console
from typer.main import get_command
from typer.testing import CliRunner
from typesafe_sdk import (
    TypeSafeAPIConnectionError,
    TypeSafeAPITimeoutError,
    TypeSafeAuthenticationError,
    TypeSafeBadRequestError,
    TypeSafeRateLimitError,
)

import jev_file_organizer.classifier as classifier_module
import jev_file_organizer.cli as cli
from jev_file_organizer import config, plans
from jev_file_organizer.cli import app
from jev_file_organizer.extraction import TextExtractor
from jev_file_organizer.folder_config import FolderGuidance
from jev_file_organizer.models import Decision, DecisionStatus, FileEvidence, FolderOption
from jev_file_organizer.organizer import create_plan
from jev_file_organizer.plans import PlanStore

runner = CliRunner()


def normalized(output: str) -> str:
    return " ".join(click.unstyle(output).replace("│", "").split())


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
    assert "refusing API key file" in normalized(result.output)


def test_doctor_does_not_claim_the_key_is_valid(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TYPESAFE_API_KEY", "unchecked")

    result = runner.invoke(app, ["doctor", "--path", str(tmp_path)])

    assert result.exit_code == 0
    assert "configured (not validated)" in normalized(result.stdout)


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ([], True),
        (["--no-discover"], False),
        (["--existing-folders-only"], False),
        (["--discover-folders"], True),
    ],
)
def test_discovery_can_be_disabled_with_new_and_legacy_flags(
    monkeypatch, arguments: list[str], expected: bool
) -> None:
    captured = {}
    signature = inspect.signature(cli.run)

    def fake_run(*args) -> None:
        captured.update(signature.bind(*args).arguments)

    monkeypatch.setattr(cli, "run", fake_run)

    result = runner.invoke(app, arguments)

    assert result.exit_code == 0
    assert captured["discover_folders"] is expected


def test_legacy_and_new_discovery_flags_cannot_be_mixed() -> None:
    result = runner.invoke(app, ["--existing-folders-only", "--discover"])

    assert result.exit_code == 2
    assert "not both" in normalized(result.stderr)


def test_root_help_fits_80_columns_and_documents_every_option() -> None:
    result = runner.invoke(app, ["--help"], env={"COLUMNS": "80"})
    output = click.unstyle(result.output)
    command = get_command(app)
    commands = [command, *command.commands.values(), *command.commands["cache"].commands.values()]

    assert result.exit_code == 0
    assert "…" not in output
    assert "[skip|rename]" in output
    assert "Typical flow: jfo → jfo apply <plan-id> → jfo undo" in normalized(output)
    assert [
        (each.name, param.name)
        for each in commands
        for param in each.params
        if isinstance(param, click.Option) and not param.hidden and not param.help
    ] == []


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--path", ".", "undo"], "--path/-p cannot come before 'undo'"),
        (["--apply", "apply", "plan"], "--apply cannot come before 'apply'"),
        (["--concurrency", "2", "undo"], "--concurrency cannot come before 'undo'"),
        (
            ["-v", "--no-cache", "doctor"],
            "--cache/--no-cache, --verbose/-v cannot come before 'doctor'",
        ),
    ],
)
def test_root_options_before_a_subcommand_are_rejected(arguments: list[str], message: str) -> None:
    result = runner.invoke(app, arguments)

    assert result.exit_code == 2
    assert message in normalized(result.stderr)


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

    assert "Legacy in-tree plans" in result.stderr
    assert "no applied plans found" in result.stderr


class FailingClassifier:
    cache_namespace = "failing"

    def __init__(self, error: Exception) -> None:
        self.error = error

    def classify(self, *args) -> list[Decision]:
        raise self.error

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("error", "arguments", "expected"),
    [
        (
            TypeSafeAuthenticationError(
                401,
                {"error": "Cannot authenticate with the provided API key"},
                httpx2.Headers({"x-typesafe-request-id": "req_0123456789abcdef"}),
                endpoint="POST https://api.typesafe.example/v1/models/jev-latest/answers",
            ),
            [],
            ["401 Cannot authenticate with the provided API key", "jfo configure"],
        ),
        (
            TypeSafeBadRequestError(400, {"error": "Unknown model: nope-9"}, httpx2.Headers()),
            ["--model", "nope-9"],
            ["400 Unknown model: nope-9", "--model: nope-9"],
        ),
        (
            TypeSafeBadRequestError(
                400,
                {"error": "bad"},
                httpx2.Headers(),
                endpoint="POST https://api.example/v1/models/jev-latest/run",
            ),
            [],
            ["400 bad"],
        ),
        (
            TypeSafeBadRequestError(
                400, {"error": "Input exceeds context limit for jev-latest."}, httpx2.Headers()
            ),
            [],
            ["400 Input exceeds context limit for jev-latest."],
        ),
        (
            TypeSafeBadRequestError(400, "first line\nsecond line", httpx2.Headers()),
            [],
            ["400 first line second line"],
        ),
        (
            TypeSafeRateLimitError(429, {"error": "Slow down on nope-9"}, httpx2.Headers()),
            ["--model", "nope-9"],
            ["429 Slow down on nope-9"],
        ),
        (
            TypeSafeAPIConnectionError("Connection error: [Errno 111] Connection refused"),
            [],
            ["Connection error: [Errno 111] Connection refused"],
        ),
        (TypeSafeAPITimeoutError(10.0), [], ["Request timed out (timeout=10.0)."]),
    ],
)
def test_api_errors_print_the_server_reason_on_stderr(
    labeled_folder, monkeypatch, error: Exception, arguments: list[str], expected: list[str]
) -> None:
    root = labeled_folder[0]
    monkeypatch.setattr(classifier_module, "JevClassifier", lambda *args: FailingClassifier(error))

    quiet = runner.invoke(app, ["--path", str(root), *arguments])
    verbose = runner.invoke(app, ["--path", str(root), "-v", *arguments])

    assert quiet.exit_code == verbose.exit_code == 1
    lines = click.unstyle(quiet.stderr).strip().splitlines()
    assert len(lines) <= 2
    assert expected[0] in lines[0]
    assert all(text in normalized(quiet.stderr) for text in expected)
    assert ("--model:" in normalized(quiet.stderr)) is any("--model:" in text for text in expected)
    assert ("jfo configure" in quiet.stderr) is isinstance(error, TypeSafeAuthenticationError)
    assert "Traceback" not in quiet.output
    assert expected[0] not in normalized(quiet.stdout)
    assert "Traceback" in verbose.stderr


@pytest.mark.parametrize("name", ["my sample", "audit-:smile:", "[bold]x"])
def test_preview_hint_names_the_organized_path_on_one_line(labeled_folder, name: str) -> None:
    root = labeled_folder[0].rename(labeled_folder[0].with_name(name))

    result = runner.invoke(app, ["--path", str(root)], env={"COLUMNS": "80"})
    plan_id = normalized(result.stdout).split("Plan ID: ")[1].split()[0]

    assert result.exit_code == 0
    assert any(
        f"jfo apply {plan_id} --path {shlex.quote(str(root))}" in line
        for line in click.unstyle(result.stdout).splitlines()
    )


def test_preview_warnings_go_to_stderr(labeled_folder) -> None:
    root = labeled_folder[0]
    (root / "secret.txt").write_text("private", encoding="utf-8")
    (root / ".jfo.toml").write_text('[privacy]\nexclude = ["secret.txt"]\n', encoding="utf-8")

    result = runner.invoke(app, ["--path", str(root)])

    assert result.exit_code == 0
    assert "Excluded 1 file by privacy policy." in normalized(result.stderr)
    assert "Excluded" not in result.stdout
    assert "Organization preview" in result.stdout


@pytest.mark.parametrize(
    ("stdin_tty", "stdout_tty", "arguments", "answer", "moved"),
    [
        (True, True, [], "n\n", False),
        (True, True, [], "y\n", True),
        (True, True, ["--yes"], "", True),
        (True, False, [], "", True),
        (False, True, [], "", True),
        (False, False, [], "", True),
    ],
)
def test_apply_confirms_only_when_stdin_and_stdout_are_terminals(
    labeled_folder,
    monkeypatch,
    stdin_tty: bool,
    stdout_tty: bool,
    arguments: list[str],
    answer: str,
    moved: bool,
) -> None:
    root = labeled_folder[0]
    monkeypatch.setattr(
        _NamedTextIOWrapper, "isatty", lambda self: stdin_tty if self is sys.stdin else stdout_tty
    )

    result = runner.invoke(app, ["--path", str(root), "--apply", *arguments], input=answer)

    assert result.exit_code == 0
    assert ("Apply 1 move and create 0 folders? [y/N]" in result.stdout) is (
        stdin_tty and stdout_tty and not arguments
    )
    assert (root / "invoice.txt").exists() is not moved
    if not moved:
        assert "jfo apply" in normalized(result.stdout)


def compact(output: str) -> str:
    return "".join(click.unstyle(output).replace("│", "").split())


def test_preview_shows_every_filename_in_full_at_80_columns(labeled_folder) -> None:
    root = labeled_folder[0]
    names = [
        f"Personal flight confirmation - Lisbon to Boston - 2026-05-14 - {suffix}.txt"
        for suffix in ("booking ref", "receipt copy", "seat map")
    ]
    for name in names:
        (root / name).write_text("flight", encoding="utf-8")

    result = runner.invoke(app, ["--path", str(root), "--no-discover"], env={"COLUMNS": "80"})

    assert result.exit_code == 0
    assert "…" not in result.stdout
    assert all("".join(name.split()) in compact(result.stdout) for name in names)


def test_abstentions_show_no_destination_and_save_no_plan(labeled_folder) -> None:
    root = labeled_folder[0]

    quiet = runner.invoke(app, ["--path", str(root), "-t", "0.96", "--all"])
    verbose = runner.invoke(app, ["--path", str(root), "-t", "0.96", "--all", "-v"])

    assert quiet.exit_code == verbose.exit_code == 0
    assert "invoice.txt" in quiet.stdout
    assert "Finance" not in quiet.stdout
    assert "(best guess: Finance)" in normalized(verbose.stdout)
    assert "Nothing to move: 1 file left in place." in normalized(quiet.stdout)
    hidden = runner.invoke(app, ["--path", str(root), "-t", "0.96"])
    assert "invoice.txt" not in hidden.stdout
    assert "… 1 more (use --all)" in click.unstyle(hidden.stdout)
    assert "Plan ID" not in quiet.stdout
    assert not list(PlanStore(root).directory.glob("*"))


def test_no_match_without_a_request_shows_no_confidence(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "loose.txt").write_text("text", encoding="utf-8")
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")
    monkeypatch.setattr(classifier_module, "JevClassifier", lambda *args: FinanceTaxesClassifier())

    result = runner.invoke(app, ["--path", str(tmp_path), "--all"])

    assert result.exit_code == 0
    assert "no match — text loose.txt" in normalized(result.stdout)


@pytest.mark.parametrize(
    ("collision", "expected"),
    [
        ("skip", "→ Finance/Taxes (exists — use --collision rename)"),
        ("rename", "→ Finance/Taxes/invoice (1).txt"),
    ],
)
def test_collision_rows_say_what_happens(labeled_folder, collision: str, expected: str) -> None:
    root = labeled_folder[0]
    (root / "Finance" / "Taxes" / "invoice.txt").write_text("older", encoding="utf-8")

    result = runner.invoke(
        app, ["--path", str(root), "--no-discover", "--collision", collision, "-v"]
    )

    assert result.exit_code == 0
    assert expected in normalized(result.stdout)
    assert "destination already exists" not in result.stdout


def test_apply_prints_the_plan_once(labeled_folder) -> None:
    root = labeled_folder[0]

    result = runner.invoke(app, ["--path", str(root), "--apply"])

    lines = click.unstyle(result.stdout).splitlines()

    assert result.exit_code == 0
    assert sum(line.startswith("│ move") for line in lines) == 1
    assert "Applied 1 move and created 0 folders." in normalized(result.stdout)
    assert "Previewed 1 file in" in normalized(result.stdout)


@pytest.mark.parametrize(("arguments", "rows"), [([], 50), (["--all"], 56)])
def test_preview_caps_move_rows_unless_all(
    labeled_folder, arguments: list[str], rows: int
) -> None:
    root = labeled_folder[0]
    for index in range(55):
        (root / f"receipt-{index:02}.txt").write_text("receipt", encoding="utf-8")

    result = runner.invoke(app, ["--path", str(root), "--no-discover", *arguments])
    lines = click.unstyle(result.stdout).splitlines()

    assert result.exit_code == 0
    assert sum(line.startswith("│ move") for line in lines) == rows
    assert ("… 6 more (use --all)" in click.unstyle(result.stdout)) is (rows == 50)


@pytest.mark.parametrize("tty", [True, False])
def test_progress_appears_only_when_stderr_is_a_terminal(
    labeled_folder, monkeypatch, tty: bool
) -> None:
    root = labeled_folder[0]
    monkeypatch.setattr(cli, "err_console", Console(stderr=True, force_terminal=True))
    monkeypatch.setattr(
        _NamedTextIOWrapper, "isatty", lambda self: tty and self.name == "<stderr>"
    )

    result = runner.invoke(app, ["--path", str(root)])

    assert result.exit_code == 0
    assert ("1/1 files routed" in click.unstyle(result.stderr)) is tty
    assert "files routed" not in result.stdout


@pytest.mark.parametrize(
    ("done", "phase", "text"),
    [
        (0, "extract", "Extracting · 0/3 files routed"),
        (1, "classify", "Asking Jev · 1/3 files routed"),
        (3, "done", "Finishing · 3/3 files routed"),
    ],
)
def test_progress_names_the_phase_and_counts_routed_files(
    done: int, phase: str, text: str
) -> None:
    assert cli.progress_text(done, 3, phase) == text


def test_evaluate_shows_the_predicted_folder_for_low_confidence_files(labeled_folder) -> None:
    root, manifest, _, classifier = labeled_folder
    classifier.confidences = {"Finance": 0.75, "Taxes": 0.95}
    manifest.write_text(json.dumps({"expected": {"invoice.txt": None}}), encoding="utf-8")

    result = runner.invoke(app, ["evaluate", str(root), "-m", str(manifest), "-t", "0.8"])

    assert result.exit_code == 0
    assert "(best guess: Finance)" in normalized(result.stdout)
    assert "Plan summary" not in result.stdout


def test_cached_filename_only_evidence_stays_labelled(labeled_folder, monkeypatch) -> None:
    root = labeled_folder[0]

    def unreadable(self, path: Path) -> tuple[str, str]:
        raise ValueError("unreadable")

    monkeypatch.setattr(TextExtractor, "_convert", unreadable)

    first = runner.invoke(app, ["--path", str(root)])
    second = runner.invoke(app, ["--path", str(root)])

    assert first.exit_code == second.exit_code == 0
    assert "Extraction cache: 1 hit," in click.unstyle(second.stdout)
    assert "name only" in second.stdout


@pytest.mark.parametrize("collision", ["skip", "rename"])
def test_saved_plan_matches_the_preview_when_a_destination_fills_before_saving(
    labeled_folder, monkeypatch, collision: str
) -> None:
    root = labeled_folder[0]
    render = cli.render_plan

    def render_then_occupy(*args) -> None:
        render(*args)
        (root / "Finance" / "Taxes" / "invoice.txt").write_text("arrived", encoding="utf-8")

    monkeypatch.setattr(cli, "render_plan", render_then_occupy)

    result = runner.invoke(app, ["--path", str(root), "--collision", collision])
    [document] = PlanStore(root).documents()
    [saved] = [item for item in document["decisions"] if item["source"] == "invoice.txt"]
    applied = runner.invoke(app, ["apply", document["id"], "--path", str(root)])

    assert result.exit_code == 0
    assert (saved["status"], saved["destination"]) == ("move", "Finance/Taxes/invoice.txt")
    assert applied.exit_code == 1
    assert "destination exists" in normalized(applied.stderr)
    assert (root / "invoice.txt").read_text(encoding="utf-8") == "tax invoice"


LEGACY_PLAN = {
    "version": 1,
    "id": "20261201-090921-00cd85",
    "status": "applied",
    "created_at": "2026-12-01T09:09:21.578053+00:00",
    "root": "/elsewhere",
    "root_id": [105, 2585378],
    "threshold": 0.7,
    "model": "jev-latest",
    "folders": [
        {
            "path": "Finance",
            "confidence": 0.9,
            "supporting_files": ["a.txt"],
            "request_id": None,
            "rationale": "",
        }
    ],
    "decisions": [
        {
            "source": "a.txt",
            "destination": "Finance/a.txt",
            "choice": "folder_0",
            "confidence": 0.9,
            "status": "move",
            "extraction": "markitdown",
            "probabilities": {},
            "request_id": None,
            "detail": None,
            "fingerprint": "1:1797066561547928005",
        }
    ],
    "applied_at": "2026-12-01T09:09:21.580345+00:00",
}


def write_plan(root: Path, document: object) -> None:
    directory = PlanStore(root).directory
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{LEGACY_PLAN['id']}.json").write_text(json.dumps(document), encoding="utf-8")


@pytest.mark.parametrize(
    "document",
    [
        [],
        None,
        {},
        {**LEGACY_PLAN, "status": []},
        {**LEGACY_PLAN, "created_at": 1},
        {**LEGACY_PLAN, "applied_at": None},
        {**LEGACY_PLAN, "decisions": None},
        {**LEGACY_PLAN, "decisions": [{"status": "move", "source": "a.txt"}]},
        {**LEGACY_PLAN, "folders": [{}]},
    ],
)
@pytest.mark.parametrize(("arguments", "exit_code"), [(["plans"], 0), (["undo"], 1)])
def test_malformed_plan_files_are_skipped(
    tmp_path: Path, document: object, arguments: list[str], exit_code: int
) -> None:
    write_plan(tmp_path, document)

    result = runner.invoke(app, [*arguments, "--path", str(tmp_path)])

    assert result.exit_code == exit_code
    assert "not a JFO plan" in normalized(result.stderr)
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_plans_saved_by_the_previous_release_still_load(tmp_path: Path) -> None:
    write_plan(tmp_path, LEGACY_PLAN)

    result = runner.invoke(app, ["plans", "--path", str(tmp_path)])

    assert result.exit_code == 0
    assert f"{LEGACY_PLAN['id']} 2026-12-01" in normalized(result.stdout)
    assert "applied 1" in normalized(result.stdout)


@pytest.mark.parametrize(
    ("name", "hint"),
    [(None, False), (".secret", True), (".git/config", False), ("sub/.secret", True)],
)
def test_an_empty_folder_says_there_is_nothing_to_organize(
    tmp_path: Path, monkeypatch, name: str | None, hint: bool
) -> None:
    if name:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("hidden", encoding="utf-8")
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")
    monkeypatch.setattr(classifier_module, "JevClassifier", lambda *args: FinanceTaxesClassifier())

    result = runner.invoke(app, ["--path", str(tmp_path)])

    assert result.exit_code == 0
    assert f"No files to organize in {tmp_path}." in normalized(result.stdout)
    assert ("use --include-hidden" in result.stdout) is hint
    assert "Summary" not in result.stdout
    assert not list(PlanStore(tmp_path).directory.glob("*"))


def interrupt_after_first_move(monkeypatch) -> None:
    real = plans.move_no_replace
    calls = []

    def move(source: Path, target: Path) -> None:
        real(source, target)
        if not source.name.startswith(".jfo-") and not calls:
            calls.append(source)
            raise KeyboardInterrupt

    monkeypatch.setattr(plans, "move_no_replace", move)


def interrupt_after_transition(monkeypatch, status: str) -> None:
    real = PlanStore._transition

    def transition(self, plan_id: str, document: dict, new_status: str) -> None:
        real(self, plan_id, document, new_status)
        if new_status == status:
            raise KeyboardInterrupt

    monkeypatch.setattr(PlanStore, "_transition", transition)


def interrupt_validation(monkeypatch) -> None:
    def validate(self, document: dict) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(PlanStore, "_validate_apply", validate)


@pytest.mark.parametrize(
    ("interrupt", "message", "moved"),
    [
        (interrupt_validation, "Interrupted: no moves from this plan remain.", False),
        (interrupt_after_first_move, "Interrupted: no moves from this plan remain.", False),
        (
            lambda monkeypatch: interrupt_after_transition(monkeypatch, "applied"),
            "Interrupted after the plan was applied; use jfo undo {id} --path {root} "
            "to reverse it.",
            True,
        ),
    ],
)
def test_interrupted_apply_reports_the_saved_state(
    labeled_folder, monkeypatch, interrupt, message: str, moved: bool
) -> None:
    root = labeled_folder[0]
    preview = runner.invoke(app, ["--path", str(root)])
    plan_id = normalized(preview.stdout).split("Plan ID: ")[1].split()[0]
    interrupt(monkeypatch)

    result = runner.invoke(app, ["apply", plan_id, "--path", str(root)])

    assert result.exit_code == 130
    assert message.format(id=plan_id, root=root) in normalized(result.stderr)
    assert "PLAN_ROLLBACK" not in result.output
    assert (root / "invoice.txt").exists() is not moved


@pytest.mark.parametrize(
    ("interrupt", "with_id", "message"),
    [
        (
            interrupt_after_first_move,
            True,
            "Interrupted: run jfo undo {id} --path {root} to recover.",
        ),
        (
            lambda monkeypatch: interrupt_after_transition(monkeypatch, "undone"),
            True,
            "Interrupted: undo had completed.",
        ),
        (
            lambda monkeypatch: interrupt_after_transition(monkeypatch, "undone"),
            False,
            "Interrupted; check jfo plans --path {root}.",
        ),
    ],
)
def test_interrupted_undo_reports_the_saved_state(
    labeled_folder, monkeypatch, interrupt, with_id: bool, message: str
) -> None:
    root = labeled_folder[0]
    applied = runner.invoke(app, ["--path", str(root), "--apply"])
    [plan_id] = [document["id"] for document in PlanStore(root).documents()]
    interrupt(monkeypatch)

    result = runner.invoke(app, ["undo", *([plan_id] if with_id else []), "--path", str(root)])
    finished = runner.invoke(app, ["undo", plan_id, "--path", str(root)])

    assert applied.exit_code == 0
    assert result.exit_code == 130
    assert message.format(id=plan_id, root=root) in normalized(result.stderr)
    assert (root / "invoice.txt").is_file()
    assert finished.exit_code == (0 if interrupt is interrupt_after_first_move else 1)


@pytest.mark.parametrize("interrupted", [True, False])
def test_ctrl_c_at_the_apply_prompt_keeps_the_preview(
    labeled_folder, monkeypatch, interrupted: bool
) -> None:
    root = labeled_folder[0]
    monkeypatch.setattr(_NamedTextIOWrapper, "isatty", lambda self: True)

    def confirm(*args, **kwargs) -> bool:
        try:
            raise KeyboardInterrupt if interrupted else EOFError
        except (KeyboardInterrupt, EOFError):
            raise click.Abort() from None

    monkeypatch.setattr(cli.typer, "confirm", confirm)

    result = runner.invoke(app, ["--path", str(root), "--apply"])
    [plan_id] = [document["id"] for document in PlanStore(root).documents()]

    assert (root / "invoice.txt").is_file()
    if interrupted:
        assert result.exit_code == 130
        assert (
            f"Interrupted: the plan was saved as a preview; run jfo apply {plan_id} "
            f"--path {root} to apply it."
        ) in normalized(result.stderr)
    else:
        assert result.exit_code == 1
        assert "Aborted" in result.output
