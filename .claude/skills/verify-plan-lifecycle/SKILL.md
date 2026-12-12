---
name: verify-plan-lifecycle
description: Model-check JFO's plan apply, undo, rollback and crash recovery with TLA+. Use before merging any change to src/jev_file_organizer/plans.py (PlanStore.apply, undo, _roll_back, _status, _records, Journal, move_no_replace, remove_owned_folder, remove_empty_folder, check_undo, require_real_parents, regular_identity, sync_directories) or to write_private, sync or sync_directory in state.py, or when asked whether a crash, Ctrl-C, power loss or outside process can lose or misplace a user's file.
---

# Verify the plan lifecycle

`specs/PlanLifecycle.tla` models one plan, which creates `new` and `new/sub` through randomly named staging folders and moves `src/a` to `new/a` and `src/b` to `new/sub/b`. Each syscall and each fsynced journal line is one step. Up to two JFO processes run. A process can be killed or interrupted with Ctrl-C between any two steps, and power can fail, which reverts every change not yet made durable. One outside action may happen at any time: create a file (including inside a JFO folder), create a planned folder, hard-link a file at its destination, edit a file, or delete the emptied original folder. TLC checks every interleaving.

| Property | Plain sentence | Harm if broken |
| --- | --- | --- |
| NoFileLost | Every original file is reachable by some name. | User data is gone. |
| NoClobber | JFO never replaces or removes a file or folder another process created. | A user's own file, link or folder is destroyed. |
| Containment | JFO never creates a name outside the root. | A tampered plan writes anywhere. |
| ApplyAtomicity | `preview` means the pre-apply tree and `applied` means the post-apply tree. | The plan lies about where files are. |
| UndoRestores | `undone` means every file is back home and nothing JFO made is left. | Undo reports success with files still moved. |
| RollbackFinishes, UndoFinishes | If the user keeps rerunning jfo, an interrupted plan ends in `preview` or `undone`, unless an outside process made that unsafe (`Blocked`). | A plan is stuck forever. |

The status the properties read is `Status`, which mirrors `PlanStore._status`, the status `load()` reports.

## Coverage and sync

Sync commit: `916865b` (fix/crash-safe-plans). The spec describes `src/jev_file_organizer/plans.py` and `state.py` at that commit.

| Spec | Code |
| --- | --- |
| `ApplyLoad` … `ApplyDeleteJournal`, `ValidApply`, `ApplyRaise`, `ApplyTry` | `PlanStore.apply`, `_validate_apply`, `_stored_status` |
| `ApplyStep`, `ApplyStage`, `ApplyStaged`, `StepAct`, `StepDone`, `StepReady`, `Begin`, `Moved` | `Journal.step`, `Journal.record`, `move_no_replace`, `require_real_parents`, `regular_identity` |
| `RbRead`, `Rb`, `RbRmdir`, `RbUnstage`, `RbUnstageRmdir`, `RbSync` … `RbDeleteJournal` | `PlanStore._roll_back`, `_records`, `remove_empty_folder` |
| `UndoLoad` … `UndoDeleteJournal`, `Restored`, `CheckUndo`, `UndoFolder` | `PlanStore.undo`, `check_undo` |
| `Owned`, `Remove` | `remove_owned_folder` |
| `TouchedSync` | `sync_directories` before publishing applied, rolled_back or undone |
| `Status` | `PlanStore._status`, `journal_ends` |
| `Store`, `StoreSync`, `PlanDirSync` | `write_private`, `sync_directory`, `open_journal` |
| `Start`, `lock` | `PlanStore._locked` |
| `Resolves` | `PlanStore._resolve` (lexical; rejects `..`) |
| `Statuses`, `Refused` | status strings and `APPLY_REFUSALS`, kept equal by `tests/test_plan_lifecycle_spec.py` |

Move the sync commit forward only after you have read every change to these functions since the sync commit, made the spec describe the new code, and run both checks below.

Assumptions and what is not modelled:
- There is one plan, so apply's and undo's refusal while another plan is interrupted is out of scope. Plan creation, pruning, id collisions and state-directory creation are also out.
- Symlinks are not modelled; `require_real_parents` is modelled as "the parent folders exist". Outside renames and deletes of files are not modelled, and nested roots are out.
- Each staging name is fixed per folder in the model; in the code it is fresh and random for every attempt.
- The main config assumes no outside process creates a folder at a staging name, which it would have to guess (32 random bits) or read from the private journal. With that action (`EnvKinds` plus `"stage"`), NoClobber fails. Interrupt apply after `record("begin", None, dst, staging)` and before `staging.mkdir()`; the outside folder appears at the staging path; rollback's `remove_empty_folder` deletes it, because it does not compare the `staged` identity. Everything else holds with that action, and a file created inside a JFO staging folder is never lost or removed.
- Durability: a tree change is durable after `sync_directories` or kernel writeback, and a power loss reverts the tree to its last durable state. The sync is modelled for the whole tree, not per folder, so a missing folder in the sync set is not caught. Renames are atomic across a power loss.
- An unsupported atomic rename is modelled as a refusal before anything is touched.
- Bounds: 2 files, 2 folders, 2 processes, 2 faults, 1 outside action.

## Run

```bash
scripts/check_tla.sh            # full model; non-zero exit on any violation (about 50 s)
scripts/check_tla.sh --mutants  # each deliberate bug is caught, and the real code passes the same setting (about 25 s)
```

The script uses `$TLA_JAR`, then `/opt/tla/tla2tools.jar`, then a cached copy, and downloads TLA+ tools v1.8.0 only if none exists. It always verifies the sha256. It needs Java 11 or newer. The `Mutants` constant lists the deliberate bugs. Each row in the script first runs the code (`Mutants = {}`) as a control on the same setting.

At the sync commit both checks pass: 180,645 distinct states, depth 67.

## On a change to covered code

1. Diff the covered functions against the sync commit. If nothing in the table changed, run the checks and stop.
2. Update the matching spec actions so that each describes the new code, one syscall or fsynced journal line per step. Write the update from the code, not from the result. Change a property only when the promise changed on purpose, and cite the evidence.
3. Run both checks. Read every result with `/statechart`. It turns a violation into its shortest path in plain words and draws the state chart when the check passes.
4. Replay each counterexample against `plans.py`, one action per step. If any step cannot happen in the code, the model is wrong; fix the spec and say what was wrong. If every step can happen, it is a bug; report it with the steps in the code's words, and do not weaken the property.
5. A pass proves nothing if the step never runs, so confirm that the changed action is reachable (for example, add a temporary invariant `pc[p] # "<label>"` and see it fail). Keep each mutant breaking the new code, then move the sync commit.
