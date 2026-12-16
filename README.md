# JFO — intelligent file organization, with an undo button

JFO is a preview-first command-line organizer powered by [Jev](https://typesafe.ai/) and [Microsoft MarkItDown](https://github.com/microsoft/markitdown). Run it inside a messy folder, review a color-coded plan, and apply only the moves that clear your confidence threshold.

It can use folders you already have or propose new ones from repeated filenames, file types, document vocabulary, and your own rules. Every applied plan can be undone.

> **Pre-release:** JFO is being prepared for its first public release. The package name and installation flow are implemented but not yet published to PyPI.

> **Docker is not required.** End users install JFO as an isolated command-line tool. Docker is used only for reproducible development and CI.

**[Read the complete usage guide](USAGE.md)** · [Roadmap](ROADMAP.md) · [Apache 2.0 license](LICENSE)

<p align="center"><img src="docs/images/preview.svg" width="640" alt="jfo previewing a plan for a messy Downloads folder: proposed folders, a summary, and each move with its confidence"/></p>

<p align="center"><i>A preview of a messy Downloads folder. Nothing moves until <code>jfo apply</code>, and <code>jfo undo</code> puts it all back.</i></p>

## Why JFO

- **Preview first.** Running `jfo` does not move files.
- **Confidence gated.** No move can occur below `0.70`; you can raise the threshold.
- **Reversible.** Plans are fingerprinted, validated before application, and undoable.
- **Transparent folder discovery.** `jfo candidates` shows every candidate name and exactly where it came from—without calling Jev.
- **Content aware.** MarkItDown extracts bounded evidence from PDFs, Office files, Outlook messages, HTML, CSV, JSON, archives, and other supported formats. Images and audio contribute only their filename.
- **Safe fallback.** Unsupported or failed conversions use only the filename.
- **Context aware.** Optional `.jfo.toml` files add descriptions, rules, and candidate names at any level of the tree.

## How it works

```mermaid
flowchart LR
    A[Files in each folder] --> B[Bounded MarkItDown evidence]
    B --> C[Local word counts and candidate mining]
    C --> D[Jev confidence scores]
    D --> E[Colored preview and saved plan]
    E -->|jfo apply| F[Create folders and move files]
    E -->|Do nothing| G[Filesystem unchanged]
    F -->|jfo undo| A
```

JFO walks the tree recursively and simulates every approved hop before changing anything. A file can therefore receive a complete destination such as `Finance/Taxes/2026` in one plan, with every parent-to-child decision clearing the confidence threshold. Existing nested folders can form multi-hop routes; a newly proposed folder is always a leaf for that plan, preventing unbounded generated hierarchies.

## Quick start

JFO requires Python 3.12 or 3.13. Once the package is published, the recommended installation will be:

```bash
uv tool install --python 3.13 jev-file-organizer
```

For the current source checkout:

```bash
./scripts/install.sh .
```

Configure your TypeSafe API key using a hidden prompt, then verify the installation:

```bash
jfo configure
jfo doctor
```

Now organize any folder:

```bash
cd ~/Downloads
jfo
```

The [usage guide](USAGE.md) covers installation, folder selection, previews, applying and undoing plans, configuration, caching, evaluation, and troubleshooting.

Or provide the root-level destinations directly:

```bash
jfo -f "Finance, Travel, Medical"
```

The supplied names become the root destination allowlist for that plan. Existing matching
folders are reused, missing folders are proposed, and unsupported folders are not created.
Repeat `-f` instead of using commas when that reads better.

The command prints proposed folders, a summary by destination and status, up to 50 suggested moves (`--all` shows every file), and a plan ID. Nothing has moved yet. When no file qualifies, JFO says so and saves no plan.

```bash
jfo apply <plan-id>  # Apply exactly what was previewed
jfo undo             # Restore the latest applied plan
```

For a one-command preview and apply:

```bash
jfo --apply
```

`--apply` asks for confirmation only when the plan has moves and both standard input and standard output are terminals; redirecting either stream skips the prompt, and `--yes` skips it explicitly. Preview-first use is recommended until you know how JFO behaves on your files.

Preview options go before any subcommand, as in `jfo --path ~/Inbox`. Subcommand options go after it, as in `jfo undo --path ~/Inbox`; JFO rejects `jfo --path ~/Inbox undo` rather than ignore the path.

## Where folder names come from

JFO generates a bounded set of candidate names locally, then asks Jev whether each candidate is a coherent category for multiple files. Inspect the complete pre-Jev list with:

```bash
jfo candidates
```

Example:

```text
Candidate             Source
Screenshots           repeated in 3 filenames
Software Installers   2 .dmg
Archives              1 .tar.gz, 1 .zip
Finance               corpus term 'payment' appears in 4 files
```

Candidates can come from:

- repeated words and phrases in filenames;
- supported file-type groups;
- words appearing across multiple extracted documents;
- candidate names explicitly supplied in `.jfo.toml`.

A candidate is not automatically created. Jev must approve the category, enough files must independently clear the placement threshold, and you must apply the saved plan.

## Useful commands

```bash
jfo                              # Preview recursive organization
jfo candidates                   # Explain local candidates; no Jev request
jfo apply <plan-id>              # Apply a saved, validated plan
jfo undo                         # Undo the latest applied plan
jfo plans                        # List saved plans for this folder
jfo doctor                       # Check runtime, key, and folder access
jfo init --recursive             # Add optional config templates
jfo --no-discover                # Never propose new folders
jfo --threshold 0.85             # Demand higher placement confidence
jfo --path /another/folder       # Organize without changing directory
jfo --help                       # Show every option
```

Important controls:

| Option | Purpose |
| --- | --- |
| `--threshold FLOAT` | Placement threshold from `0.70` to `1.00` |
| `--folders TEXT`, `-f TEXT` | Root destination names, comma-separated or repeated |
| `--max-pages N` | Retain at most N detected page or slide sections |
| `--max-chars N` | Cap retained text per file |
| `--discover / --no-discover` | Propose new folders or use only existing ones |
| `--max-new-folders N` | Limit proposed folders per parent |
| `--min-folder-files N` | Require N qualifying assignments before creating a folder |
| `--cache / --no-cache` | Enable or disable the local extraction cache |
| `--refresh-cache` | Re-extract files and replace cached evidence |
| `--collision skip\|rename` | Handle an occupied destination name |
| `--concurrency N` | Send up to N Jev requests at once, from 1 to 16 (default 4) |
| `--apply`, `--yes` | Move files after the preview; `--yes` skips the terminal prompt |
| `--verbose` | Show extraction and Jev request diagnostics and full tracebacks |

## Add your own organization rules

Create configuration templates:

```bash
jfo init
jfo init --recursive
```

Edit `.jfo.toml` in any folder:

```toml
description = "Incoming household and business documents"
context = "Prefer a small number of durable categories over narrow topics."
rules = [
  "Keep tax documents separate from ordinary receipts.",
  "Travel bookings stay together.",
]

[discovery]
candidate_names = ["Finance", "Travel", "Medical"]
```

Context and rules inherit from ancestor folders. A child folder can add more specific guidance without repeating the parent configuration.

## Safety and privacy

JFO changes files only after an explicit apply operation. A saved plan contains source fingerprints, approved folders, destinations, confidence values, and Jev request IDs. Before moving anything, JFO verifies that every source and destination still matches the preview. Each move is a single atomic rename that refuses to replace an existing file, so JFO needs a filesystem that supports one (APFS, HFS+, ext4, XFS, Btrfs and most local filesystems do); elsewhere, or across filesystems, it refuses the move and rolls back rather than risk an overwrite. If apply fails or is interrupted, including by Ctrl-C, JFO moves everything back; after a crash or hard kill, the next `jfo apply` or `jfo undo` of that plan finishes the rollback first, and `jfo` refuses to create a new plan until you do. Only one JFO process at a time can change a folder's plans.

Undo is refused if a moved file changed, its original path is occupied, or its original folder is gone. An interrupted undo resumes where it stopped when you run `jfo undo` again. JFO is not a backup; important data should still be backed up independently.

To classify files, JFO sends Jev:

- filenames and bounded extracted text samples (discovery samples at most 200 files);
- corpus word and document-frequency counts;
- candidate folder names and their local source evidence;
- applicable descriptions, context, and rules.

Nothing else leaves your machine. Extraction runs locally: audio is not transcribed, images are not described by a model, and no cloud conversion service is used.

The TypeSafe API key is stored in the operating system's user configuration directory with user-only permissions. You may instead provide `TYPESAFE_API_KEY` through the environment. JFO never loads `.env` files, including any in the folder being organized or its parents. Docker Compose separately loads this checkout's own `.env` into the container (see `compose.yaml`). Do not commit `.env` files.

Credential files such as `.env`, private keys, and certificate bundles are excluded by default. Add project-specific rules to any `.jfo.toml`:

```toml
[privacy]
exclude = ["private/**", "**/secrets/**"]
redact = ["(?i)customer-[0-9]+", "[A-Za-z0-9._%+-]+@example\\.com"]
```

Exclude patterns are case-insensitive and match at any depth below the folder whose `.jfo.toml` declares them, so `private/*` also excludes `Work/private/x.txt`. A leading `/` anchors a pattern to the declaring folder, so `/private/*` excludes only that folder's `private` directory. `*` and `?` match within one path segment, `[...]` matches a character class, and `**` matches any number of segments. When a folder matches, everything beneath it is excluded, its `.jfo.toml` is not read, and it is never offered or proposed as a destination. Redaction patterns from every `.jfo.toml` outside excluded folders apply to the whole run.

Run `jfo payloads . --include-hidden` to inspect the redacted evidence and context that may be sent to Jev; this command makes no Jev request. `jfo cache inspect .` summarizes local caches without displaying their contents, and `jfo cache clear .` removes only regenerable cache files.

Redaction happens before extracted evidence enters the cache and again at the final Jev request boundary. JFO keeps its caches and saved plans outside the folder it organizes, and never scans its own state: caches live in your user cache directory (`~/.cache/jfo/cache` on Linux, `~/Library/Caches/jfo/cache` on macOS) and plans in your user state directory (`~/.local/state/jfo/plans` on Linux, `~/Library/Application Support/jfo/plans` on macOS). Applying, undoing, and `jfo init` still change the organized folder by design. Plans contain filenames and routing metadata but not extracted document text. Earlier versions kept `.jfo-cache.json` files and `.jfo/plans/` inside the organized folder. JFO no longer reads or deletes them: review and reverse those moves manually or restore from a trusted backup, then delete `.jfo/` and any `.jfo-cache.json` files yourself. Caches outlive the folders they describe; `jfo cache clear --all` removes every cache, including those of deleted folders, and leaves plans alone.

## Extraction behavior

MarkItDown is installed with only its local parsing extras: PDF, Word, PowerPoint, Excel, and Outlook. JFO registers only MarkItDown's local document converters (text, HTML, RSS, ZIP, Office, notebooks, PDF, Outlook, EPUB, and CSV), so audio is never transcribed even if the speech-recognition packages are installed. JFO retains only the configured first page-marked sections when page or slide boundaries survive conversion, and always enforces the character limit.

MarkItDown 0.1.7 does not expose a stop-after-N-pages conversion API, so the initial conversion may still process the complete document. Files over 32 MB are not converted in full: text-like files (CSV, TSV, TXT, Markdown, JSON, log, XML, HTML) contribute the decoded text of their first `8 × --max-chars` bytes, with HTML converted to Markdown, and every other format contributes only its filename (`filename_too_large`). The local cache prevents repeat conversion when filename, size, modification time, and extraction settings are unchanged.

## Measure performance

JFO includes a reproducible 22-file mixed-format benchmark and reports accuracy, move precision and recall, coverage, abstention, latency, performance by file type, confidence reliability, and a threshold curve:

```bash
poetry run python scripts/generate_evaluation_corpus.py
poetry run jfo evaluate evaluation-corpus \
  --manifest evaluation-manifest.json \
  --report evaluation-report.json
```

The calibration reuses one Jev run and recommends the highest-coverage tested threshold that reaches `--target-precision` (default `0.95`) on that corpus. Customize the sweep with `--thresholds`. Pin `--model` when comparing formal runs, and do not treat a small-corpus recommendation as a universal guarantee.

## Development

Run the checks CI runs:

```bash
poetry install --with dev
poetry run ruff check .
poetry run pytest
```

Run against another folder through Docker without installing locally. The runtime image contains only JFO and its dependencies; Compose passes the key from this checkout's `.env`:

```bash
cp .env.example .env
JFO_TARGET=/absolute/path docker compose run --rm jfo
```

The project supports Python 3.12 and 3.13. See `ROADMAP.md` for correction learning, richer explanations, scale controls, and public distribution work.

## Formal verification

[`specs/PlanLifecycle.tla`](specs/PlanLifecycle.tla) is a TLA+ model of how plans are applied, undone, and recovered after a kill, Ctrl-C, power loss, or an unsupported rename while other processes touch the folder. It checks that no file is lost, no outside file or folder is replaced or removed, the plan status always matches the tree, and interrupted plans recover. Run it with Java 11 or newer:

```bash
scripts/check_tla.sh            # check the model
scripts/check_tla.sh --mutants  # confirm the check catches deliberate bugs
```

The model covers one plan with two files and two folders. It assumes that no outside process creates a folder at JFO's random staging name. It also groups a few steps into one: the plan validation checks, the step checks with their `begin` record, the temp-file write with its rename, and the folder sync before publishing a status. `.claude/skills/verify-plan-lifecycle/SKILL.md` lists every assumption and which code each part of the model covers.

## Public release status

Before the first public release, the project still needs:

- community and security-reporting policies;
- continuous integration on macOS and Linux;
- a GitHub-to-PyPI Trusted Publisher and protected release environment;
- a TestPyPI rehearsal followed by the first signed GitHub release.

Bug reports and contributions will open after the public repository and contribution policy are in place.

## License

JFO is available under the [Apache License 2.0](LICENSE).
