# JFO Usage Guide

JFO is a preview-first command-line organizer powered by Jev. It reads filenames and bounded document text, scores possible destinations, and saves a plan before it changes anything.

The default safety rule is simple: running `jfo` creates a preview; only `jfo apply <plan-id>` or `jfo --apply` moves files. A move must have a Jev confidence of at least `0.70`.

## Install and configure

JFO currently supports Python 3.12 and 3.13. Until the first PyPI release, install it from a source checkout:

```bash
git clone https://github.com/nitinnat/jev-file-organizer.git
cd jev-file-organizer
./scripts/install.sh .
```

The installer uses `uv tool` when available and falls back to `pipx`. Docker is not required to use JFO.

Save your TypeSafe API key using the private interactive prompt, then check the installation:

```bash
jfo configure
jfo doctor
```

`jfo doctor` reports a saved or exported key as "configured (not validated)": it makes no network request, so a wrong key first shows up as a `401` when you preview. You can provide `TYPESAFE_API_KEY` through the environment instead. JFO never loads `.env` files, including any in the folder it organizes or its parents. Docker Compose separately loads the repository checkout's own `.env` (see `compose.yaml`). Do not commit API keys or `.env` files.

## Choose how folders are selected

### Let JFO discover folders

Change into the folder you want to organize and run:

```bash
cd ~/Downloads
jfo
```

JFO proposes a small set of category names from repeated filename concepts, file-type groups, document word counts, and optional configuration. Jev must approve a proposed category, and enough files must independently qualify for it before the folder appears in the plan. Discovery sends Jev word counts and candidate sources for every file, but text samples from at most 200 files, spread across file types.

### Supply the folder names yourself

Use `-f` or `--folders` when you already know the categories you want:

```bash
jfo -f "Finance, Travel, Medical"
```

The option can also be repeated:

```bash
jfo -f Finance -f Travel -f Medical
```

These names become the root-level destination allowlist for the plan. Existing matching folders are reused. Missing folders are proposed only when enough files clear the confidence threshold; an empty or weak category is not created.

### Use only folders that already exist

```bash
jfo --no-discover
```

This disables new-folder proposals. At every level, files are evaluated against the immediate child folders already present under their parent. JFO continues through approved children until it reaches the deepest qualifying destination.

## Review the preview

A normal run prints:

- proposed folders, discovery confidence, supporting-file count, and candidate source;
- a summary of how many files go to each destination and how many stay, and why;
- one row per move or collision with its status, confidence, evidence (`text`, or `name only` when Jev judged the filename alone), filename, and destination, up to 50 rows; a final line counts the rows not shown, and `--all` shows every file, including those that stay;
- the saved plan ID, elapsed time, approval count, and extraction-cache statistics.

Files that stay show no destination. With `--verbose`, they show Jev's best guess, and every row shows its route and confidences. When no file qualifies, JFO prints `Nothing to move` and saves no plan. In a terminal, a progress line on standard error names the current phase (extracting, asking Jev) and counts files whose routing is complete, such as `Asking Jev · 7/40 files routed`.

Common statuses are:

| Status | Meaning |
| --- | --- |
| `move` | The best destination cleared the confidence threshold. |
| `low conf` | Jev suggested a folder, but the score was too low to move the file. |
| `no match` | No supplied or discovered folder was a suitable destination. Confidence shows `—` when Jev was not asked. |
| `collision` | The destination already contains the same filename; preview again with `--collision rename` to move it under a numbered name. |
| `missing` | The file disappeared between the scan and saving the plan. |

Files that do not qualify remain where they are. The preview itself does not create folders or move files.

## Apply and undo a plan

Apply exactly the plan you reviewed:

```bash
jfo apply <plan-id>
```

Before moving anything, JFO validates the source fingerprints, destinations, and approved folder set saved in the plan. If the tree changed after preview, it refuses unsafe work. It also refuses plans with two moves to the same destination or with paths inside `.git`, `.jfo`, `.venv`, or `__pycache__`. Each move is a single atomic rename that refuses to replace an existing file, so JFO needs a filesystem that supports one (APFS, HFS+, ext4, XFS, Btrfs and most local filesystems do); elsewhere, or across filesystems, it refuses the move and rolls back rather than risk an overwrite. On a case-insensitive volume, two destinations that differ only in letter case make apply fail safely and roll back.

If apply fails or is interrupted, including by Ctrl-C, JFO moves every file back and returns the plan to `preview`. JFO records each completed step in a journal next to the plan, so a crash or hard kill can be recovered: the next `jfo apply <plan-id>` rolls the plan back and then applies it, and `jfo undo` rolls it back and reports that the plan is a preview again. Until then, `jfo` refuses to create a new plan for that folder. Recovery never deletes a file it cannot prove is its own: if another program changed a path while JFO was interrupted, the command stops, names the paths, and leaves the plan as it is until you resolve them and run `jfo undo <plan-id>` again.

Undo the latest applied plan:

```bash
jfo undo
```

Undo restores the moved files and removes folders that JFO created if they are empty. It refuses to overwrite an occupied original path or restore a file that changed after it was moved. It also refuses to recreate a missing original folder. If undo is interrupted, run `jfo undo <plan-id>` again; it skips files it already restored and finishes the rest. Plans are keyed by the organized folder's absolute path, so run `jfo undo` from the folder's original location; after moving or renaming the folder, JFO reports no applied plans.

List the saved plans for a folder, newest first, with their status and move count:

```bash
jfo plans
```

A plan moves through these statuses:

| Status | Meaning |
| --- | --- |
| `preview` | Saved and not applied. `jfo apply <plan-id>` applies it. |
| `applying` | Apply was cut off by a crash. The next `jfo apply` or `jfo undo` of this plan rolls it back. |
| `applied` | Every move finished. `jfo undo` reverses it. |
| `undoing` | Undo was cut off. `jfo undo` finishes it. |
| `undone` | Every file is back where it was. |

Only one JFO process at a time can apply, undo, or save plans for a folder; a second one is refused until the first finishes. Unreadable plan files are skipped with a warning.

### Safety model

JFO guarantees that an apply or undo interrupted at any point, by Ctrl-C, a crash, or a power loss, can be recovered to the tree as it was before or after that plan with `jfo undo` or `jfo apply`. It never replaces an existing file, and on a filesystem without an atomic no-replace rename it refuses to move anything rather than risk one. While a plan is interrupted, JFO refuses to create, apply, or undo any other plan for that folder. Recovery deletes only files and folders it can prove it created; anything it cannot account for is left in place and reported.

Two cases are out of scope. JFO does not defend against a hostile process on the same account that races its individual file operations, for example swapping a folder for a symlink between a check and the next system call. Plans applied with JFO 0.2 or earlier did not record the identity of the folders they created, so undoing them leaves those folders in place.

For a one-command preview and apply:

```bash
jfo --apply
```

When the plan has moves and both standard input and standard output are terminals, JFO shows the preview and asks `Apply N moves and create M folders? [y/N]`. Answering no keeps the saved plan and prints the `jfo apply <plan-id>` command for it. Redirecting either stream, as scripts and pipes do, skips the prompt; add `--yes` or `-y` to skip it explicitly. Preview and explicit apply are recommended until you are comfortable with the results.

## Organize another path

JFO uses the current directory by default. Use `--path` when you do not want to change directories:

```bash
jfo --path ~/Documents/Inbox
jfo -f "Work, Personal, Archive" --path ~/Documents/Inbox
jfo apply <plan-id> --path ~/Documents/Inbox
jfo undo --path ~/Documents/Inbox
```

Preview options such as `--path` and `--apply` go before any subcommand; a subcommand's own options go after its name. JFO rejects `jfo --path ~/Documents/Inbox undo` instead of silently undoing the current directory's plan. When you preview another path, the printed `jfo apply` command includes `--path`.

Organization is recursive. JFO evaluates one parent-to-child hop at a time, but previews the deepest approved path and applies it as one move. For example, a root file can be planned directly into `Finance/Taxes/2026` when each existing folder in that path clears the threshold. Newly proposed folders are leaves for the current plan; run JFO again after applying if you want it to discover children inside them.

## Add rules and context

Create an optional configuration template in the current folder:

```bash
jfo init
```

Add templates to the existing folder tree:

```bash
jfo init --recursive
```

Edit `.jfo.toml` to describe the folder and guide decisions:

```toml
description = "Incoming household and business documents"
context = "Prefer a few durable categories over narrow topics."
rules = [
  "Keep tax documents separate from ordinary receipts.",
  "Travel bookings stay together.",
]

[discovery]
candidate_names = ["Finance", "Travel", "Medical"]
```

Descriptions, context, and rules inherit from ancestor folders. Child configuration can add more specific guidance.

## Inspect folder candidates

See every locally generated candidate before Jev filters them:

```bash
jfo candidates
```

This is a read-only audit and does not call Jev. It shows the evidence that produced each candidate, such as repeated filename terms, document vocabulary, file-type groups, or `.jfo.toml` entries.

## Useful options

| Option | Purpose |
| --- | --- |
| `-f, --folders TEXT` | Supply root destinations as a comma-separated list or repeated option. |
| `-p, --path PATH` | Organize a folder other than the current directory. |
| `-t, --threshold FLOAT` | Raise the placement threshold above the `0.70` minimum. |
| `--discover / --no-discover` | Propose new folders, or disable new-folder proposals. |
| `--max-new-folders N` | Limit proposed folders per parent. |
| `--min-folder-files N` | Require at least N qualifying files before creating a folder. |
| `--max-pages N` | Retain at most N detected page or slide sections per file. |
| `--max-chars N` | Limit retained extraction text per file. |
| `--cache / --no-cache` | Enable or disable extraction caching. |
| `--refresh-cache` | Re-extract files and replace matching cache entries. |
| `--collision skip\|rename` | Skip occupied destinations or choose a safe alternate name. |
| `--include-hidden` | Include hidden files and folders. |
| `--all` | Show every file in the preview, not only the first 50 moves. |
| `--concurrency N` | Send up to N Jev requests in parallel, from 1 to 16 (default 4). Lower it if Jev rate-limits you. |
| `--apply`, `-y, --yes` | Move files after the preview; `--yes` skips the terminal prompt. |
| `-v, --verbose` | Show extraction and Jev request diagnostics and full tracebacks. |
| `--model TEXT` | Select a Jev model alias or pinned version. |

Run `jfo --help` for the installed version's complete option list.

## Extraction, caching, and privacy

JFO uses Microsoft MarkItDown for every supported format. If a format is unsupported or conversion fails, it classifies from the filename only. Retained evidence is bounded by `--max-pages` and `--max-chars`.

MarkItDown may still process an entire document before JFO truncates the retained result. Files over 32 MB are not converted in full: text-like files (CSV, TSV, TXT, Markdown, JSON, log, XML, HTML) contribute the decoded text of their first `8 × --max-chars` bytes, with HTML converted to Markdown, and every other format is classified from its filename only (`filename_too_large`). JFO stores reusable evidence in your user cache directory (`~/.cache/jfo/cache` on Linux, `~/Library/Caches/jfo/cache` on macOS), never inside the organized folder, keyed by filename, size, modification time, extraction settings, and cache version. Use `--refresh-cache` after changing extraction behavior or when you want to force conversion again.

Jev receives filenames, bounded evidence, local word counts, candidate names and sources, and applicable rules or context. Nothing else leaves the machine, and audio is not transcribed. `.env`, private keys, and certificate bundles are excluded by default. Add rules to any `.jfo.toml` when needed:

```toml
[privacy]
exclude = ["private/**"]
redact = ["(?i)account-[0-9]+"]
```

`exclude` values are case-insensitive path globs that match at any depth below the folder whose `.jfo.toml` declares them, gitignore-style. `*.kdbx`, `secrets`, `private/*`, and `./secret.txt` all match as the trailing part of a path, so the root's `private/*` also excludes `Work/private/x.txt`. A leading `/` anchors a pattern to the declaring folder: the root's `/private/*` excludes `private/x.txt` but not `Work/private/x.txt`. `*` and `?` match within one path segment, `[...]` matches a character class, and `**` matches zero or more segments. When a folder matches, its whole subtree is excluded, configuration files inside it are not read, and it is neither offered nor proposed as a destination, including names passed with `-f`.

`redact` values are regular expressions replaced with `[REDACTED]` before evidence enters the cache and again before a Jev request. Patterns from every `.jfo.toml` outside excluded folders apply everywhere. Invalid regular expressions, or a pattern that takes longer than one second on a single value, stop the run with an error before anything unredacted is sent or cached. Folders finished before such an error may already have sent their redacted requests to Jev and saved their cache entries; the folder that fails is not saved to the cache, and the run does not prune stale entries. Each `.jfo.toml` key must have the documented type: `description` and `context` are strings, `[discovery]` and `[privacy]` are tables, and `rules`, `candidate_names`, `exclude`, and `redact` are lists of strings.

Use `jfo payloads .` to inspect the redacted payload evidence without contacting Jev. Its standard output is plain JSON, so `jfo payloads . | python -m json.tool` works; notes go to standard error. Add `--include-hidden` to audit hidden inputs too. Use `jfo cache inspect .` for cache counts and size, or `jfo cache clear .` to remove that folder's regenerable extraction and classification caches. Plans, stored in your user state directory (`~/.local/state/jfo/plans` on Linux, `~/Library/Application Support/jfo/plans` on macOS), are left untouched. Earlier versions kept `.jfo-cache.json` files and `.jfo/plans/` inside the organized folder. JFO no longer reads or deletes them: review and reverse those moves manually or restore from a trusted backup, then delete `.jfo/` and any `.jfo-cache.json` files yourself.

Caches hold redacted extracted text and outlive the folders they describe. Each successful scan drops cache entries for files it no longer reads, such as newly excluded ones. `jfo cache clear PATH` needs the folder to still exist; to remove every cache, including those of deleted or moved folders, run `jfo cache clear --all` or delete the cache directory (`~/.cache/jfo/cache` on Linux, `~/Library/Caches/jfo/cache` on macOS).

## Measure organizer performance

JFO can evaluate decisions against a labeled JSON manifest without moving files. The bundled benchmark spans deep paths, Office documents, PDF, image, email-like text, audio, archive, corrupt, ambiguous, collision, and prompt-injection cases:

```bash
poetry run python scripts/generate_evaluation_corpus.py
poetry run jfo evaluate evaluation-corpus \
  --manifest evaluation-manifest.json \
  --thresholds 0.70,0.75,0.80,0.85,0.90,0.95 \
  --target-precision 0.95 \
  --report evaluation-report.json
```

One minimum-threshold Jev run supplies the scores for the threshold curve, so calibration does not repeat equivalent model requests. JFO also reports results by file extension, observed accuracy by confidence band, and correct/wrong moves and abstentions. It rejects missing, unsafe, or incomplete manifests instead of silently producing misleading metrics. Pin `--model` when comparing formal runs.

## Troubleshooting

Start with:

```bash
jfo doctor
```

- **Missing API key:** run `jfo configure` or export `TYPESAFE_API_KEY`.
- **Jev request failed:** JFO prints the server's status and reason on standard error. A `401` means the key is wrong; run `jfo configure` or check `TYPESAFE_API_KEY`. When the server reports an unknown model or model not found, JFO also asks you to check `--model`; other `400` errors, such as a context limit, are about the request itself. Add `-v` for the full traceback.
- **A file stays in place:** check its preview status with `--all`. `low conf` and `no match` are intentional abstentions; add `--verbose` to see Jev's best guess.
- **A folder is not proposed:** lower neither the hard safety floor nor support requirements casually; first inspect `jfo candidates`, add a clear `.jfo.toml` candidate or rule, or supply the folder with `-f`.
- **Stale extracted evidence:** run with `--refresh-cache`.
- **Destination already exists:** choose `--collision rename`, or resolve the conflicting file yourself and preview again.
- **Apply is refused:** the folder changed after preview. Generate a fresh plan and review it.
- **Another JFO process is changing plans:** wait for the other `jfo` run on the same folder to finish, then retry.

## Command reference

```text
jfo                              Preview recursive organization
jfo -f "Finance, Travel"         Preview using supplied root destinations
jfo candidates                   Explain local candidate generation
jfo apply <plan-id>              Apply a saved and validated plan
jfo undo                         Undo the latest applied plan
jfo plans                        List saved plans and their status
jfo cache clear --all            Remove every JFO cache
jfo configure                    Save a TypeSafe API key privately
jfo doctor                       Check credentials and runtime dependencies
jfo init --recursive             Create optional config templates
jfo evaluate <path> --manifest…  Run labeled evaluation without moving files
jfo --help                       Show all options
```

JFO is an organizer, not a backup. Keep important files backed up independently.
