---
name: verify-plan-lifecycle
description: Model-check JFO's plan apply, undo, rollback and crash recovery with TLA+. Use before merging any change to src/jev_file_organizer/plans.py (PlanStore.apply, undo, _roll_back, _status, _records, Journal, open_journal, move_no_replace, remove_owned_folder, remove_empty_folder, check_undo, require_real_parents, regular_identity, sync_directories) or to write_private, sync or sync_directory in state.py, or when asked whether a crash, Ctrl-C, power loss or outside process can lose or misplace a user's file.
---

# Verify the plan lifecycle

`specs/PlanLifecycle.tla` models one plan. It creates `new` and `new/sub` through randomly named staging folders, and moves `src/a` to `new/a` and `src/b` to `new/sub/b`. Each syscall and each fsynced journal line is one step. Up to two JFO processes run. Between any two steps a process can be killed or interrupted with Ctrl-C, power can fail (reverting every change not yet durable), or a rename can turn out to be unsupported (PlanError at that step, even after earlier steps succeeded). One outside action may also happen at any time: create a file (including inside a JFO folder or staging folder), create a planned folder, hard-link a file at its destination, edit a file, or delete the emptied original folder. TLC checks every interleaving.

| Property | Plain sentence | Harm if broken |
| --- | --- | --- |
| NoFileLost | Every original file is reachable by some name. | User data is gone. |
| NoClobber | JFO never replaces or removes a file or folder another process created. | A user's own file, link or folder is destroyed. |
| Containment | JFO never creates a name outside the root. | A tampered plan writes anywhere. |
| ApplyAtomicity | `preview` means the pre-apply tree and `applied` means the post-apply tree. Neither leaves an empty folder JFO created; a JFO folder holding an outside file stays on purpose. | The plan lies about where files are. |
| UndoRestores | `undone` means every file is back home, under the same folder rule. | Undo reports success with files still moved. |
| RollbackFinishes | If the user keeps rerunning jfo, a plan left `applying` ends in `preview` unless one of `_roll_back`'s refusals holds (`RollbackRefuses`). | Rollback is stuck forever. |
| UndoFinishes | `undoing` ends in `undone` unless one of undo's refusals holds (`UndoRefuses`). | Undo is stuck forever. |

The status the properties read is `Status`, which mirrors `PlanStore._status`, the status `load()` reports.

## Coverage and sync

Sync commit: `e9e250c` (main). Since `ca0ff17` only plan creation, a log level and plan-file shape validation changed, none of which the model covers. The spec describes `src/jev_file_organizer/plans.py` and `state.py` at that commit.

| Spec | Code |
| --- | --- |
| `ApplyLoad` … `ApplyDeleteJournal`, `ValidApply`, `ApplyRaise`, `ApplyTry` | `PlanStore.apply`, `_validate_apply`, `_stored_status` |
| `OpenJournal`, `Header`, `NewJournal` | `open_journal` (dir fsync, open/truncate, header, dir fsync) |
| `ApplyStep`, `ApplyStage`, `ApplyStaged`, `StepAct`, `RenameUnsupported`, `StepDone`, `StepReady`, `Begin`, `Moved` | `Journal.step`, `Journal.record`, `move_no_replace`, `rename_no_replace`, `require_real_parents`, `regular_identity` |
| `RbRead`, `RbMark`, `Rb`, `RbRmdir`, `RbUnstage`, `RbUnstageRmdir`, `RbSync` … `RbDeleteJournal`, `RollbackRefuses` | `PlanStore._roll_back`, `_records`, `remove_empty_folder` |
| `UndoLoad`, `UndoCheck`, `Restored`, `CheckUndo`, `UndoJournal` … `UndoDeleteJournal`, `UndoFolder`, `UndoRefuses` | `PlanStore.undo`, `check_undo` |
| `Owned`, `Remove` | `remove_owned_folder` |
| `TouchedSync` | `sync_directories` before publishing applied, rolled_back or undone |
| `Status` | `PlanStore._status`, `journal_ends` |
| `Store`, `StoreSync`, `PlanDirSync` | `write_private`, `sync_directory` |
| `Start`, `lock` | `PlanStore._locked` |
| `Resolves` | `PlanStore._resolve` (lexical; rejects `..`) |
| `Statuses`, `Refused` | status strings and `APPLY_REFUSALS`, kept equal by `tests/test_plan_lifecycle_spec.py` |

Move the sync commit forward only after you have read every change to these functions since the sync commit, made the spec describe the new code, and run both checks below.

Steps grouped on purpose (each is one TLC step):
- `_validate_apply`'s checks.
- `Journal.step`'s lstat checks together with its `begin` record.
- `write_private`'s temp-file write and fsync, together with its rename (`Store`).
- `sync_directories` over all touched folders (`TouchedSync`). It is modelled as making the whole tree durable, so a folder missing from the sync set would not be caught.

A journal line is atomic: a half-written line counts as no line, which `_records` truncates. Creating, truncating and deleting the journal file are durable when issued, so the journal's own directory fsyncs are not checked.

Assumptions and what is not modelled:
- There is one plan, so the refusals while another plan is interrupted are out of scope. Plan creation, pruning, id collisions and state-directory creation are also out.
- Symlinks are not modelled; `require_real_parents` is modelled as "the parent folders exist". Outside renames and deletes of files are not modelled, and nested roots are out.
- Each staging name is fixed per folder in the model; in the code it is fresh and random for every attempt.
- No outside process creates a folder at a staging name (`EnvKinds` "stagename", off by default); it would have to guess 32 random bits or read the private journal. With it, NoClobber fails, and everything else holds. The steps: Ctrl-C after `record("begin", None, dst, staging)` and before `staging.mkdir()`; the outside folder appears at the staging path; rollback's `remove_empty_folder` deletes it, because it does not compare the `staged` identity.
- Bounds: 2 files, 2 folders, 2 processes, 2 faults, 1 outside action.

## Run

```bash
scripts/check_tla.sh            # invariants with two processes, liveness with one; non-zero exit on any violation (about 30 s)
scripts/check_tla.sh --mutants  # each deliberate bug is caught, and the real code passes the same setting (about 15 s)
```

The script uses `$TLA_JAR` (which must exist), then `/opt/tla/tla2tools.jar`, then a cached copy. It downloads TLA+ tools v1.8.0 only if none exists, and always verifies the sha256. It needs Java 11 or newer. The `Mutants` constant lists the deliberate bugs. Each row in the script first runs the code (`Mutants = {}`), which must exit 0. Then it runs the mutant, which must exit 12 (invariant) or 13 (temporal property) and name the expected property. On any mismatch it prints TLC's output.

Liveness runs with one process because checking it with two takes about 90 s. The flock lets a second JFO process act only after the first has released it or died, and all per-process state resets then, so one process reaches the same behaviours. The `no_lock` mutant runs with two. Running TLC directly on `specs/PlanLifecycle.cfg` checks everything with two processes.

At the sync commit both checks pass: 225,185 distinct states for the invariants and 115,906 for liveness, depth 77.

## On a change to covered code

1. Diff the covered functions against the sync commit. If nothing in the table changed, run the checks and stop.
2. Update the matching spec actions so that each describes the new code, one syscall or fsynced journal line per step. Write the update from the code, not from the result. Change a property only when the promise changed on purpose, and cite the evidence.
3. Run both checks.
4. Read TLC's trace for every violation, and replay it against `plans.py` one action at a time. If any step cannot happen in the code, the model is wrong; fix the spec and say what was wrong. If every step can happen, it is a bug; report it with the steps in the code's words, and do not weaken the property. `/statechart`, if available, turns the trace into its shortest path in plain words and charts a passing model.
5. A pass proves nothing if the step never runs, so confirm that the changed action is reachable (for example, add a temporary invariant `pc[p] # "<label>"` and see it fail). Keep each mutant breaking the new code, then move the sync commit.
