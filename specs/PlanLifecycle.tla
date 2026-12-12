---------------------------- MODULE PlanLifecycle ----------------------------
(***************************************************************************)
(* The plan lifecycle of src/jev_file_organizer/plans.py: PlanStore.apply, *)
(* undo, _roll_back, _status, Journal.step, check_undo, remove_owned_folder *)
(* and move_no_replace.  One plan creates two folders (new, new/sub) and   *)
(* moves two files (src/a -> new/a, src/b -> new/sub/b).  Each folder is  *)
(* made as a randomly named staging folder, then renamed into place.  Each *)
(* syscall and *)
(* each fsynced journal line is one step.  A process can be killed or get  *)
(* Ctrl-C between any two steps, and power can fail.                       *)
(*                                                                         *)
(* The status checked is the one load() reports (_status): the stored     *)
(* status, overridden by an apply or undo journal.                         *)
(*                                                                         *)
(* Safety, at every reachable state:                                       *)
(*   NoFileLost      every original file is reachable by some name.        *)
(*   NoClobber       JFO never replaces or removes a file or folder        *)
(*                   another process created.                              *)
(*   Containment     JFO never creates a name outside the root.           *)
(*   ApplyAtomicity  status preview means the pre-apply tree (no moved     *)
(*                   file, staging folder, or empty JFO folder left);      *)
(*                   status applied means the post-apply tree.             *)
(*   UndoRestores    status undone means every file is back at its         *)
(*                   original path and nothing JFO made is left.           *)
(*   (A JFO-created folder that holds an outside process's file is left   *)
(*   in place on purpose; NothingLeft only forbids empty ones.)            *)
(* Liveness, if the user keeps rerunning jfo apply and jfo undo:           *)
(*   RollbackFinishes  a plan left applying by a dead process ends in      *)
(*                     preview, unless one of _roll_back's refusals holds   *)
(*                     (RollbackRefuses).                                  *)
(*   UndoFinishes      undoing ends in undone, unless one of undo's        *)
(*                     refusals holds (UndoRefuses).                       *)
(*                                                                         *)
(* Steps grouped on purpose (each is one TLC step): _validate_apply's      *)
(* checks; Journal.step's lstat checks with its "begin" record;            *)
(* write_private's temp-file write and fsync with its rename (Store);      *)
(* sync_directories over all touched folders (TouchedSync).  A journal    *)
(* line is atomic: a half-written line counts as no line, which _records   *)
(* truncates.  Creating, truncating and deleting the journal file are      *)
(* durable when issued, so the journal's own directory fsyncs are not      *)
(* checked.  No outside process creates a folder at a staging name         *)
(* (EnvKinds "stagename" is off in the main config).                      *)
(*                                                                         *)
(* Durability: journal lines and status renames follow plans.py's fsyncs;  *)
(* journal creation and deletion are durable at once.                     *)
(* A change to the organized tree is durable after sync_directories or     *)
(* kernel writeback; a power loss reverts the tree to its last durable     *)
(* state, so any prefix of unsynced changes may survive.  Renames are      *)
(* atomic across a power loss.                                             *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
    Procs,       \* JFO processes the user may start
    MaxCrashes,  \* bound on kills, Ctrl-C presses and power losses
    EnvBudget,   \* bound on outside-process actions
    Tampered,    \* TRUE: the plan file may name a destination outside the root
    Faults,      \* subset of {"kill", "ctrl-c", "power-loss", "no-atomic-rename"}
    EnvKinds,    \* outside actions, subset of {"create", "mkdir", "link", "edit", "rmdir", "stagefile", "stagename"}
    Mutants      \* {} is the code. Deliberate bugs, each caught by scripts/check_tla.sh --mutants:
                 \*   rename_replace         move_no_replace replaces an existing target
                 \*   folder_by_name         remove_owned_folder ignores the recorded identity
                 \*   folder_rmtree          remove_owned_folder deletes a non-empty folder
                 \*   undo_skip_on_existence undo skips a move whose original path exists
                 \*   undo_ignores_errors    undo carries on past a failed step
                 \*   undo_no_resume_skip    a resumed undo re-checks files it already restored
                 \*   no_touched_sync        apply, rollback and undo skip sync_directories
                 \*   rollback_after_applied apply rolls back even when the stored status is applied
                 \*   status_no_dir_fsync    write_private skips sync_directory
                 \*   no_resolve_guard       _resolve accepts paths outside the root
                 \*   no_lock                _locked never takes the flock
                 \*   rollback_no_resume     _roll_back refuses a journal that already has a "rollback" line

M(x) == x \in Mutants
None == "none"
Files == {"a", "b"}
Src == [f \in Files |-> "src/" \o f]
FilePaths == {"src/a", "src/b", "new/a", "new/sub/b", "new/x", ".jfo-new/x", "../b"}
DirPaths == {"src", "new", "new/sub", ".jfo-new", "new/.jfo-sub"}   \* last two: the random staging names
Parent == [p \in FilePaths \cup DirPaths |->
             CASE p \in {"src/a", "src/b"} -> "src"
               [] p \in {"new/a", "new/x", "new/sub", "new/.jfo-sub"} -> "new"
               [] p = "new/sub/b" -> "new/sub"
               [] p = ".jfo-new/x" -> ".jfo-new"
               [] p = "../b" -> ".."
               [] OTHER -> "."]
\* Folders between a path and the root, checked by require_real_parents.
Above == [p \in FilePaths \cup DirPaths |->
            CASE p \in {"src/a", "src/b"} -> {"src"}
              [] p \in {"new/a", "new/x", "new/sub", "new/.jfo-sub"} -> {"new"}
              [] p = "new/sub/b" -> {"new", "new/sub"}
              [] p = ".jfo-new/x" -> {".jfo-new"}
              [] OTHER -> {}]
InRoot(p) == p # "../b"
EnvId(p) == "env:" \o p
JfoId(d) == "jfo:" \o d                             \* identity of the folder JFO staged for d
Statuses == {"preview", "applying", "applied", "undoing", "undone"}
Refused == {"applied", "undoing", "undone"}         \* APPLY_REFUSALS

VARIABLES
    status,      \* stored status in <id>.json, as the running system reads it
    statusDisk,  \* the stored status that survives a power loss
    jkind,       \* first journal line: "apply", "undo", "other", or none (no journal)
    fwd,         \* step -> identity in its forward "begin" ("mkdir" for folders), before any "rollback"
    staged,      \* folder step -> identity in its "staged" record
    back,        \* move step -> identity in the last "begin" for (destination -> source)
    marked,      \* the journal has a "rollback" line
    tail,        \* kind of the last journal line
    fs, fsDisk,  \* file path -> inode, now and as durable
    dirs, dirsDisk, \* folder path -> identity, now and as durable ("." and ".." always exist)
    edited,      \* original files whose fingerprint an outside process changed
    envNames,    \* <<path, identity>> names an outside process created
    envFresh,    \* those created since the tree was last durable
    envLeft, crashes,
    escape,      \* the plan file names ../b instead of new/sub/b
    lock,        \* holders of the flock on <plandir>/lock
    pc, ret, k,  \* per process: program counter, rollback caller, step index
    resume,      \* per process: undo found the plan undoing
    todo         \* per process: moves undo will reverse (pending)

journal == <<jkind, fwd, staged, back, marked, tail>>
tree == <<fs, fsDisk, dirs, dirsDisk, envFresh>>
env == <<edited, envNames, envLeft, escape>>
procs == <<lock, pc, ret, k, resume, todo>>
vars == <<status, statusDisk, journal, tree, crashes, env, procs>>

Dst == [f \in Files |-> IF f = "a" THEN "new/a" ELSE IF escape THEN "../b" ELSE "new/sub/b"]
\* _steps(): one folder per planned folder, shallowest first, then one move per decision.
Steps == << [src |-> None, tgt |-> "new"], [src |-> None, tgt |-> "new/sub"],
            [src |-> Src["a"], tgt |-> Dst["a"]], [src |-> Src["b"], tgt |-> Dst["b"]] >>
N == 4                                               \* Len(Steps)
Folders == {"new", "new/sub"}
Stage == <<".jfo-new", "new/.jfo-sub">>
FirstMove == 3
FileOf == [i \in FirstMove..N |-> IF i = 3 THEN "a" ELSE "b"]
Resolves == M("no_resolve_guard") \/ InRoot(Dst["b"])            \* _resolve
\* Journal.step(source, target): forward for apply, back for rollback and undo.
From(i, d) == IF d = "fwd" THEN Steps[i].src ELSE Steps[i].tgt
To(i, d) == IF d = "fwd" THEN Steps[i].tgt ELSE Steps[i].src
Dir(pre) == IF pre = "apply" THEN "fwd" ELSE "back"

\* PlanStore._status and journal_ends
Status == CASE jkind = "apply" /\ status \in {"preview", "applying"} ->
                 IF tail = "rolled_back" THEN "preview" ELSE "applying"
            [] jkind = "undo" /\ status \in {"applied", "undoing"} -> "undoing"
            [] OTHER -> status

IsDir(d) == IF d \in {".", ".."} THEN TRUE ELSE dirs[d] # None
RealParents(p) == \A d \in Above[p] : dirs[d] # None              \* require_real_parents
Lexists(p) == IF p \in DirPaths THEN dirs[p] # None ELSE fs[p] # None
Empty(d) == \A p \in FilePaths \cup DirPaths : Parent[p] = d => ~Lexists(p)
Fresh(i) == i \in Files /\ i \notin edited                         \* fingerprint matches
Reachable(i) == \E p \in FilePaths : fs[p] = i
\* remove_owned_folder: the recorded identity is there and the folder is empty.
Owned(d, id) == id # None /\ dirs[d] # None /\ (dirs[d] = id \/ M("folder_by_name"))
                /\ (Empty(d) \/ M("folder_rmtree"))
Remove(d) == /\ dirs' = [x \in DirPaths |-> IF x = d \/ (M("folder_rmtree") /\ d \in Above[x]) THEN None ELSE dirs[x]]
             /\ fs' = [p \in FilePaths |-> IF M("folder_rmtree") /\ d \in Above[p] THEN None ELSE fs[p]]
             /\ UNCHANGED <<fsDisk, dirsDisk, envFresh>>

Goto(p, l) == pc' = [pc EXCEPT ![p] = l]
Release(p) == /\ pc' = [pc EXCEPT ![p] = "idle"]
              /\ lock' = lock \ {p}
              /\ ret' = [ret EXCEPT ![p] = None]
              /\ k' = [k EXCEPT ![p] = 0]
              /\ resume' = [resume EXCEPT ![p] = FALSE]
              /\ todo' = [todo EXCEPT ![p] = {}]
Keep(p) == UNCHANGED <<lock, ret, resume, todo>>
Next1(p, d) == k' = [k EXCEPT ![p] = IF d = "fwd" THEN @ + 1 ELSE @ - 1]
Kind == IF jkind = None THEN "other" ELSE jkind     \* appending to a missing journal
Line(kind) == tail' = kind /\ jkind' = Kind          \* Journal.record: write, flush, fsync
Begin(i, d, id) ==
    /\ Line("begin")
    /\ IF d = "fwd" /\ ~marked THEN fwd' = [fwd EXCEPT ![i] = id] ELSE UNCHANGED fwd
    /\ IF d = "back" THEN back' = [back EXCEPT ![i] = id] ELSE UNCHANGED back
    /\ UNCHANGED <<staged, marked>>
Plain(kind) == Line(kind) /\ UNCHANGED <<fwd, staged, back, marked>>
Header(kind) == jkind' = kind /\ tail' = kind /\ UNCHANGED <<fwd, staged, back, marked>>
NewJournal(kind) ==
    /\ jkind' = kind /\ tail' = kind /\ marked' = FALSE
    /\ fwd' = [i \in 1..N |-> None] /\ staged' = [i \in 1..2 |-> None]
    /\ back' = [i \in FirstMove..N |-> None]
\* write_private: the fsynced temp file is renamed over <id>.json (Store),
\* then sync_directory makes the rename durable (StoreSync).
Store(s) == status' = s /\ UNCHANGED statusDisk
StoreSync == /\ statusDisk' = IF M("status_no_dir_fsync") THEN statusDisk ELSE status
             /\ UNCHANGED status
\* open_journal's sync_directory also persists an earlier status rename.
PlanDirSync == statusDisk' = status
\* sync_directories over every touched folder: the tree is durable.
TouchedSync == IF M("no_touched_sync") THEN UNCHANGED <<fsDisk, dirsDisk, envFresh>>
               ELSE fsDisk' = fs /\ dirsDisk' = dirs /\ envFresh' = {}

-----------------------------------------------------------------------------
\* A command takes the non-blocking flock or refuses without effect.

Start(p, l) == /\ pc[p] = "idle"
               /\ lock = {} \/ M("no_lock")
               /\ lock' = lock \cup {p}
               /\ Goto(p, l)
               /\ UNCHANGED <<status, statusDisk, journal, tree, crashes, env, ret, k, resume, todo>>
StartApply(p) == Start(p, "apply_load")
StartUndo(p) == Start(p, "undo_load")

RollBack(p, caller) == Goto(p, "rb_read") /\ ret' = [ret EXCEPT ![p] = caller]

\* apply's except BaseException: committed if the stored status reads applied.
ApplyRaise(p) ==
    /\ IF status = "applied" /\ ~M("rollback_after_applied")
         THEN Release(p)                            \* keep the journal, re-raise
         ELSE RollBack(p, "raise") /\ UNCHANGED <<lock, k, resume, todo>>

\* What each caller does when a step raises (OSError or PlanError).
Fail(p, pre) ==
    CASE pre = "apply" -> ApplyRaise(p)
      [] pre = "undo" /\ M("undo_ignores_errors") ->
           Next1(p, "back") /\ Goto(p, "undo") /\ Keep(p)
      [] OTHER -> Release(p)                        \* PlanError; status unchanged

\* The checks Journal.step makes before record("begin").
StepReady(i, d) ==
    LET from == From(i, d)  to == To(i, d) IN
    /\ RealParents(to) /\ (from = None \/ (RealParents(from) /\ fs[from] # None))

-----------------------------------------------------------------------------
\* Journal.step after record("begin"). pre is the caller ("apply", "rb" or "undo").

\* Folders (apply only): mkdir the staging folder, record("staged"), rename it into place.
ApplyStage(p) ==
    /\ pc[p] = "apply_stage"
    /\ LET s == Stage[k[p]] IN
       IF dirs[s] = None /\ IsDir(Parent[s])
         THEN dirs' = [dirs EXCEPT ![s] = JfoId(Steps[k[p]].tgt)] /\ Goto(p, "apply_staged")
              /\ UNCHANGED <<fs, fsDisk, dirsDisk, envFresh>> /\ Keep(p) /\ UNCHANGED k
         ELSE Fail(p, "apply") /\ UNCHANGED tree
    /\ UNCHANGED <<status, statusDisk, journal, crashes, env>>

ApplyStaged(p) ==
    /\ pc[p] = "apply_staged"
    /\ Line("staged") /\ staged' = [staged EXCEPT ![k[p]] = dirs[Stage[k[p]]]]
    /\ UNCHANGED <<fwd, back, marked>>
    /\ Goto(p, "apply_act")
    /\ UNCHANGED <<status, statusDisk, tree, crashes, env, lock, ret, k, resume, todo>>

\* An outside name inside the staging folder moves with it.
Moved(n) == IF n[1] = ".jfo-new/x" THEN <<"new/x", n[2]>> ELSE n

\* move_no_replace: one rename that fails with EEXIST instead of replacing.
StepAct(p, pre) ==
    /\ pc[p] = pre \o "_act"
    /\ LET d == Dir(pre)  i == k[p]  to == To(i, d) IN
       IF From(i, d) = None
         THEN LET s == Stage[i] IN                   \* staging folder -> planned folder
              IF dirs[to] = None /\ IsDir(Parent[to])
                THEN /\ dirs' = [dirs EXCEPT ![to] = dirs[s], ![s] = None]
                     /\ fs' = IF i = 1 THEN [fs EXCEPT !["new/x"] = fs[".jfo-new/x"], ![".jfo-new/x"] = None] ELSE fs
                     /\ envFresh' = {Moved(n) : n \in envFresh}
                     /\ Goto(p, pre \o "_done") /\ Keep(p) /\ UNCHANGED <<k, fsDisk, dirsDisk>>
                ELSE Fail(p, pre) /\ UNCHANGED tree
         ELSE LET from == From(i, d) IN
              IF (fs[to] = None \/ M("rename_replace")) /\ IsDir(Parent[to])
                THEN /\ fs' = [fs EXCEPT ![to] = fs[from], ![from] = None]
                     /\ Goto(p, pre \o "_done") /\ Keep(p) /\ UNCHANGED <<k, fsDisk, dirs, dirsDisk, envFresh>>
                ELSE Fail(p, pre) /\ UNCHANGED tree
    /\ envNames' = IF From(k[p], Dir(pre)) = None THEN {Moved(n) : n \in envNames} ELSE envNames
    /\ UNCHANGED <<status, statusDisk, journal, edited, envLeft, escape>>

StepDone(p, pre) ==
    /\ pc[p] = pre \o "_done"
    /\ Plain("done") /\ Next1(p, Dir(pre))
    /\ Goto(p, IF pre = "apply" THEN "apply_step" ELSE pre)
    /\ UNCHANGED <<status, statusDisk, tree, crashes, env>> /\ Keep(p)

\* rename_no_replace unsupported here (ENOSYS, EINVAL, ENOTSUP, EXDEV): PlanError,
\* which can happen after earlier steps succeeded. Counts as a fault.
RenameUnsupported(p, pre) ==
    /\ pc[p] = pre \o "_act" /\ "no-atomic-rename" \in Faults /\ crashes < MaxCrashes
    /\ crashes' = crashes + 1 /\ Fail(p, pre)
    /\ UNCHANGED <<status, statusDisk, journal, tree, env>>

JournalStep(p) == \E pre \in {"apply", "rb", "undo"} :
    (StepAct(p, pre) /\ UNCHANGED crashes) \/ RenameUnsupported(p, pre) \/ StepDone(p, pre)

-----------------------------------------------------------------------------
\* PlanStore.apply

ApplyLoad(p) ==
    /\ pc[p] = "apply_load"
    /\ IF Status = "applying" THEN RollBack(p, "apply")
       ELSE Goto(p, "apply_validate") /\ UNCHANGED ret
    /\ UNCHANGED <<status, statusDisk, journal, tree, crashes, env, lock, k, resume, todo>>

\* _validate_apply. Duplicate-destination checks pass for this fixed plan.
ValidApply ==
    /\ Resolves
    /\ \A d \in Folders : dirs[d] = None /\ (IsDir(Parent[d]) \/ Parent[d] \in Folders)
    /\ \A f \in Files : /\ fs[Src[f]] # None /\ Fresh(fs[Src[f]])
                        /\ fs[Dst[f]] = None
                        /\ (IsDir(Parent[Dst[f]]) \/ Parent[Dst[f]] \in Folders)

ApplyValidate(p) ==
    /\ pc[p] = "apply_validate"
    /\ IF Status \in Refused \/ ~ValidApply THEN Release(p)
       ELSE Goto(p, "apply_journal") /\ Keep(p) /\ UNCHANGED k
    /\ UNCHANGED <<status, statusDisk, journal, tree, crashes, env>>

\* open_journal(path, root, kind): sync_directory, open(path, "w"), record(kind), sync_directory.
OpenJournal(p, pre, next) ==
    \/ /\ pc[p] = pre \o "_journal"
       /\ PlanDirSync /\ Goto(p, pre \o "_journal_open") /\ UNCHANGED <<status, journal>>
    \/ /\ pc[p] = pre \o "_journal_open"
       /\ NewJournal(None) /\ Goto(p, pre \o "_journal_header") /\ UNCHANGED <<status, statusDisk>>
    \/ /\ pc[p] = pre \o "_journal_header"
       /\ Header(IF pre = "apply" THEN "apply" ELSE "undo") /\ Goto(p, pre \o "_journal_sync")
       /\ UNCHANGED <<status, statusDisk>>
    \/ /\ pc[p] = pre \o "_journal_sync"
       /\ PlanDirSync /\ Goto(p, next) /\ UNCHANGED <<status, journal>>

ApplyJournal(p) ==
    /\ OpenJournal(p, "apply", "apply_mark_applying")
    /\ UNCHANGED <<tree, crashes, env, lock, ret, k, resume, todo>>

ApplyMarkApplying(p) ==
    /\ pc[p] = "apply_mark_applying"
    /\ Store("applying") /\ Goto(p, "apply_mark_applying_sync")
    /\ UNCHANGED <<journal, tree, crashes, env, lock, ret, k, resume, todo>>

ApplyMarkApplyingSync(p) ==
    /\ pc[p] = "apply_mark_applying_sync"
    /\ StoreSync /\ k' = [k EXCEPT ![p] = 1] /\ Goto(p, "apply_step")
    /\ UNCHANGED <<journal, tree, crashes, env, lock, ret, resume, todo>>

ApplyStep(p) ==                                      \* for each step: checks, record("begin")
    /\ pc[p] = "apply_step"
    /\ LET i == k[p] IN
       CASE i > N -> Goto(p, "apply_sync") /\ Keep(p) /\ UNCHANGED <<journal, k>>
         [] ~StepReady(i, "fwd") -> Fail(p, "apply") /\ UNCHANGED journal
         [] OTHER -> /\ Begin(i, "fwd", IF Steps[i].src = None THEN "mkdir" ELSE fs[Steps[i].src])
                     /\ Goto(p, IF Steps[i].src = None THEN "apply_stage" ELSE "apply_act")
                     /\ Keep(p) /\ UNCHANGED k
    /\ UNCHANGED <<status, statusDisk, tree, crashes, env>>

ApplySync(p) ==
    /\ pc[p] = "apply_sync"
    /\ TouchedSync /\ Goto(p, "apply_mark_applied")
    /\ UNCHANGED <<status, statusDisk, journal, fs, dirs, crashes, env, lock, ret, k, resume, todo>>

ApplyMarkApplied(p) ==
    /\ pc[p] = "apply_mark_applied"
    /\ Store("applied") /\ Goto(p, "apply_mark_applied_sync")
    /\ UNCHANGED <<journal, tree, crashes, env, lock, ret, k, resume, todo>>

ApplyMarkAppliedSync(p) ==
    /\ pc[p] = "apply_mark_applied_sync"
    /\ StoreSync /\ Goto(p, "apply_delete_journal")
    /\ UNCHANGED <<journal, tree, crashes, env, lock, ret, k, resume, todo>>

ApplyDeleteJournal(p) ==
    /\ pc[p] = "apply_delete_journal"
    /\ NewJournal(None) /\ Release(p)
    /\ UNCHANGED <<status, statusDisk, tree, crashes, env>>

\* The try block of apply: any exception here goes to ApplyRaise.
ApplyTry == {"apply_mark_applying", "apply_mark_applying_sync", "apply_step", "apply_stage",
             "apply_staged", "apply_act", "apply_done", "apply_sync",
             "apply_mark_applied", "apply_mark_applied_sync"}

-----------------------------------------------------------------------------
\* PlanStore._roll_back: replays the journal's forward records, never the plan.
\* ret: "apply", "undo", or "raise" (exception in apply).

RbRead(p) ==                                         \* _records: read, truncate a partial line
    /\ pc[p] = "rb_read"
    /\ IF marked /\ M("rollback_no_resume") THEN Release(p)
       ELSE Goto(p, "rb_mark") /\ Keep(p) /\ UNCHANGED k
    /\ UNCHANGED <<status, statusDisk, journal, tree, crashes, env>>

RbMark(p) ==                                         \* record("rollback")
    /\ pc[p] = "rb_mark"
    /\ Line("rollback") /\ marked' = TRUE /\ UNCHANGED <<fwd, staged, back>>
    /\ k' = [k EXCEPT ![p] = N] /\ Goto(p, "rb")
    /\ UNCHANGED <<status, statusDisk, tree, crashes, env>> /\ Keep(p)

Rb(p) ==                                             \* forward begins, newest first
    /\ pc[p] = "rb"
    /\ LET i == k[p]  s == Steps[i]  r == fwd[i] IN
       CASE i = 0 -> Goto(p, "rb_sync") /\ Keep(p) /\ UNCHANGED <<journal, k>>
         [] r = None -> Next1(p, "back") /\ Keep(p) /\ UNCHANGED <<journal, pc>>
         [] s.src = None /\ dirs[s.tgt] = None /\ dirs[Stage[i]] = None ->
              Next1(p, "back") /\ Keep(p) /\ UNCHANGED <<journal, pc>>
         [] s.src = None /\ ~RealParents(s.tgt) -> Release(p) /\ UNCHANGED journal
         [] s.src = None ->
              IF Owned(s.tgt, staged[i]) THEN Goto(p, "rb_rmdir") /\ Keep(p) /\ UNCHANGED <<journal, k>>
              ELSE Goto(p, "rb_unstage") /\ Keep(p) /\ UNCHANGED <<journal, k>>
         [] ~RealParents(s.src) -> Release(p) /\ UNCHANGED journal
         [] fs[s.src] = r -> Next1(p, "back") /\ Keep(p) /\ UNCHANGED <<journal, pc>>    \* home
         [] ~RealParents(s.tgt) \/ fs[s.tgt] # r -> Release(p) /\ UNCHANGED journal       \* no longer at
         [] fs[s.src] # None -> Release(p) /\ UNCHANGED journal                           \* occupied
         [] ~StepReady(i, "back") -> Release(p) /\ UNCHANGED journal
         [] OTHER -> Begin(i, "back", fs[s.tgt]) /\ Goto(p, "rb_act") /\ Keep(p) /\ UNCHANGED k
    /\ UNCHANGED <<status, statusDisk, tree, crashes, env>>

RbRmdir(p) ==
    /\ pc[p] = "rb_rmdir"
    /\ LET d == Steps[k[p]].tgt IN
       IF Empty(d) \/ M("folder_rmtree") THEN Remove(d) /\ Goto(p, "rb_unstage") /\ Keep(p) /\ UNCHANGED k
       ELSE Release(p) /\ UNCHANGED tree                \* OSError
    /\ UNCHANGED <<status, statusDisk, journal, crashes, env>>

RbUnstage(p) ==                                      \* remove_empty_folder(recorded staging path)
    /\ pc[p] = "rb_unstage"
    /\ LET s == Stage[k[p]] IN
       IF dirs[s] # None /\ (Empty(s) \/ M("folder_rmtree"))
         THEN Goto(p, "rb_unstage_rmdir") /\ UNCHANGED k
         ELSE Next1(p, "back") /\ Goto(p, "rb")       \* absent, or kept and reported
    /\ Keep(p) /\ UNCHANGED <<status, statusDisk, journal, tree, crashes, env>>

RbUnstageRmdir(p) ==
    /\ pc[p] = "rb_unstage_rmdir"
    /\ LET s == Stage[k[p]] IN
       IF Empty(s) \/ M("folder_rmtree") THEN Remove(s) /\ Next1(p, "back") /\ Goto(p, "rb") /\ Keep(p)
       ELSE Release(p) /\ UNCHANGED tree                \* OSError
    /\ UNCHANGED <<status, statusDisk, journal, crashes, env>>

RbSync(p) ==
    /\ pc[p] = "rb_sync"
    /\ TouchedSync /\ Goto(p, "rb_rolled_back")
    /\ UNCHANGED <<status, statusDisk, journal, fs, dirs, crashes, env, lock, ret, k, resume, todo>>

RbRolledBack(p) ==
    /\ pc[p] = "rb_rolled_back"
    /\ Plain("rolled_back") /\ Goto(p, "rb_mark_preview")
    /\ UNCHANGED <<status, statusDisk, tree, crashes, env, lock, ret, k, resume, todo>>

RbMarkPreview(p) ==
    /\ pc[p] = "rb_mark_preview"
    /\ Store("preview") /\ Goto(p, "rb_mark_preview_sync")
    /\ UNCHANGED <<journal, tree, crashes, env, lock, ret, k, resume, todo>>

RbMarkPreviewSync(p) ==
    /\ pc[p] = "rb_mark_preview_sync"
    /\ StoreSync /\ Goto(p, "rb_delete_journal")
    /\ UNCHANGED <<journal, tree, crashes, env, lock, ret, k, resume, todo>>

RbDeleteJournal(p) ==
    /\ pc[p] = "rb_delete_journal"
    /\ NewJournal(None)
    /\ IF ret[p] = "apply"
         THEN Goto(p, "apply_validate") /\ Keep(p) /\ UNCHANGED k
         ELSE Release(p)          \* undo returns rolled_back; "raise" re-raises
    /\ UNCHANGED <<status, statusDisk, tree, crashes, env>>

-----------------------------------------------------------------------------
\* PlanStore.undo

UndoLoad(p) ==
    /\ pc[p] = "undo_load"
    /\ CASE Status = "applying" -> RollBack(p, "undo") /\ UNCHANGED <<lock, k, resume, todo>>
         [] Status \in {"applied", "undoing"} /\ Resolves ->
              /\ Goto(p, "undo_check") /\ resume' = [resume EXCEPT ![p] = Status = "undoing"]
              /\ k' = [k EXCEPT ![p] = FirstMove] /\ UNCHANGED <<lock, ret, todo>>
         [] OTHER -> Release(p)
    /\ UNCHANGED <<status, statusDisk, journal, tree, crashes, env>>

\* A resumed undo skips a move whose original path holds, as a regular file,
\* the identity of this journal's "begin" for (destination -> source).
Restored(p, i) ==
    resume[p] /\ ~M("undo_no_resume_skip") /\ back[i] # None /\ fs[Steps[i].src] = back[i]

CheckUndo(i) ==                                      \* require_real_parents, check_undo
    LET s == Steps[i].src  d == Steps[i].tgt IN
    RealParents(d) /\ fs[s] = None /\ fs[d] # None /\ Fresh(fs[d])

UndoCheck(p) ==                                      \* one planned move per step, plan order
    /\ pc[p] = "undo_check"
    /\ LET i == k[p] IN
       CASE i > N -> Goto(p, IF resume[p] THEN "undo_mark_undoing" ELSE "undo_journal")
                     /\ k' = [k EXCEPT ![p] = 0] /\ UNCHANGED <<lock, ret, resume, todo>>
         [] ~RealParents(Steps[i].src) -> Release(p)
         [] Restored(p, i) -> Next1(p, "fwd") /\ UNCHANGED <<pc, lock, ret, resume, todo>>
         [] CheckUndo(i) -> todo' = [todo EXCEPT ![p] = @ \cup {i}] /\ Next1(p, "fwd")
                            /\ UNCHANGED <<pc, lock, ret, resume>>
         [] OTHER -> Release(p)
    /\ UNCHANGED <<status, statusDisk, journal, tree, crashes, env>>

UndoJournal(p) ==                                    \* first undo: new journal with a header
    /\ OpenJournal(p, "undo", "undo_mark_undoing")
    /\ UNCHANGED <<tree, crashes, env, lock, ret, k, resume, todo>>

UndoMarkUndoing(p) ==
    /\ pc[p] = "undo_mark_undoing"
    /\ Store("undoing") /\ Goto(p, "undo_mark_undoing_sync")
    /\ UNCHANGED <<journal, tree, crashes, env, lock, ret, k, resume, todo>>

UndoMarkUndoingSync(p) ==
    /\ pc[p] = "undo_mark_undoing_sync"
    /\ StoreSync /\ k' = [k EXCEPT ![p] = N] /\ Goto(p, "undo")
    /\ UNCHANGED <<journal, tree, crashes, env, lock, ret, resume, todo>>

Undo(p) ==                                           \* pending moves, reverse plan order
    /\ pc[p] = "undo"
    /\ LET i == k[p] IN
       CASE i < FirstMove -> k' = [k EXCEPT ![p] = 2] /\ Goto(p, "undo_folder") /\ Keep(p) /\ UNCHANGED journal
         [] i \notin todo[p] \/ (M("undo_skip_on_existence") /\ fs[Steps[i].src] # None) ->
              Next1(p, "back") /\ Keep(p) /\ UNCHANGED <<journal, pc>>
         [] ~StepReady(i, "back") -> Fail(p, "undo") /\ UNCHANGED journal
         [] OTHER -> Begin(i, "back", fs[Steps[i].tgt]) /\ Goto(p, "undo_act") /\ Keep(p) /\ UNCHANGED k
    /\ UNCHANGED <<status, statusDisk, tree, crashes, env>>

UndoFolder(p) ==                                     \* planned folders, deepest first
    /\ pc[p] = "undo_folder"
    /\ LET d == Steps[k[p]].tgt IN
       CASE k[p] = 0 -> Goto(p, "undo_sync") /\ Keep(p) /\ UNCHANGED k
         [] dirs[d] = None -> Next1(p, "back") /\ Keep(p) /\ UNCHANGED pc
         [] ~RealParents(d) -> Release(p)              \* PlanError: undo stopped
         [] Owned(d, JfoId(d)) -> Goto(p, "undo_rmdir") /\ Keep(p) /\ UNCHANGED k
         [] OTHER -> Next1(p, "back") /\ Keep(p) /\ UNCHANGED pc
    /\ UNCHANGED <<status, statusDisk, journal, tree, crashes, env>>

UndoRmdir(p) ==
    /\ pc[p] = "undo_rmdir"
    /\ LET d == Steps[k[p]].tgt IN
       IF Empty(d) \/ M("folder_rmtree") THEN Remove(d) /\ Next1(p, "back") /\ Goto(p, "undo_folder") /\ Keep(p)
       ELSE Fail(p, "undo") /\ UNCHANGED tree       \* OSError: undo stopped
    /\ UNCHANGED <<status, statusDisk, journal, crashes, env>>

UndoSync(p) ==
    /\ pc[p] = "undo_sync"
    /\ TouchedSync /\ Goto(p, "undo_mark_undone")
    /\ UNCHANGED <<status, statusDisk, journal, fs, dirs, crashes, env, lock, ret, k, resume, todo>>

UndoMarkUndone(p) ==
    /\ pc[p] = "undo_mark_undone"
    /\ Store("undone") /\ Goto(p, "undo_mark_undone_sync")
    /\ UNCHANGED <<journal, tree, crashes, env, lock, ret, k, resume, todo>>

UndoMarkUndoneSync(p) ==
    /\ pc[p] = "undo_mark_undone_sync"
    /\ StoreSync /\ Goto(p, "undo_delete_journal")
    /\ UNCHANGED <<journal, tree, crashes, env, lock, ret, k, resume, todo>>

UndoDeleteJournal(p) ==
    /\ pc[p] = "undo_delete_journal"
    /\ NewJournal(None) /\ Release(p)
    /\ UNCHANGED <<status, statusDisk, tree, crashes, env>>

-----------------------------------------------------------------------------
\* Failures. A kill releases the flock. Ctrl-C inside apply's try block goes
\* to its except clause; anywhere else it propagates like a kill. A power
\* loss kills every process and reverts every change not yet durable.

Crash(p) ==
    /\ "kill" \in Faults /\ pc[p] # "idle" /\ crashes < MaxCrashes
    /\ crashes' = crashes + 1 /\ Release(p)
    /\ UNCHANGED <<status, statusDisk, journal, tree, env>>

Interrupt(p) ==
    /\ "ctrl-c" \in Faults /\ pc[p] # "idle" /\ crashes < MaxCrashes
    /\ crashes' = crashes + 1
    /\ IF pc[p] \in ApplyTry THEN ApplyRaise(p) ELSE Release(p)
    /\ UNCHANGED <<status, statusDisk, journal, tree, env>>

PowerLoss ==
    /\ "power-loss" \in Faults /\ crashes < MaxCrashes /\ crashes' = crashes + 1
    /\ status' = statusDisk /\ fs' = fsDisk /\ dirs' = dirsDisk
    /\ envNames' = {IF n[1] = "new/x" /\ fsDisk["new/x"] # n[2] THEN <<".jfo-new/x", n[2]>> ELSE n
                    : n \in envNames \ envFresh}
    /\ envFresh' = {}
    /\ pc' = [p \in Procs |-> "idle"] /\ lock' = {}
    /\ ret' = [p \in Procs |-> None] /\ k' = [p \in Procs |-> 0]
    /\ resume' = [p \in Procs |-> FALSE] /\ todo' = [p \in Procs |-> {}]
    /\ UNCHANGED <<statusDisk, journal, fsDisk, dirsDisk, edited, envLeft, escape>>

Writeback ==                       \* the kernel persists pending changes on its own
    /\ "power-loss" \in Faults /\ <<status, fs, dirs>> # <<statusDisk, fsDisk, dirsDisk>>
    /\ \/ statusDisk' = status /\ UNCHANGED <<fsDisk, dirsDisk, envFresh>>
       \/ fsDisk' = fs /\ dirsDisk' = dirs /\ envFresh' = {} /\ UNCHANGED statusDisk
    /\ UNCHANGED <<status, journal, fs, dirs, crashes, env, procs>>

-----------------------------------------------------------------------------
\* Outside processes. Staging names (.jfo-<plan-id>-*) are assumed unused by them.

EnvCreate(p) ==                    \* a new file appears at an in-root path
    /\ IF p = ".jfo-new/x" THEN "stagefile" \in EnvKinds ELSE "create" \in EnvKinds
    /\ envLeft > 0 /\ InRoot(p) /\ fs[p] = None /\ IsDir(Parent[p])
    /\ \A n \in envNames : n[1] # p
    /\ fs' = [fs EXCEPT ![p] = EnvId(p)]
    /\ envNames' = envNames \cup {<<p, EnvId(p)>>} /\ envFresh' = envFresh \cup {<<p, EnvId(p)>>} /\ envLeft' = envLeft - 1
    /\ UNCHANGED <<status, statusDisk, journal, fsDisk, dirs, dirsDisk, crashes, edited, escape, procs>>

EnvMkdir(d) ==                     \* a new folder appears at a planned folder path
    /\ "mkdir" \in EnvKinds /\ envLeft > 0 /\ d \in Folders /\ dirs[d] = None /\ IsDir(Parent[d])
    /\ \A n \in envNames : n[1] # d
    /\ dirs' = [dirs EXCEPT ![d] = EnvId(d)]
    /\ envNames' = envNames \cup {<<d, EnvId(d)>>} /\ envFresh' = envFresh \cup {<<d, EnvId(d)>>} /\ envLeft' = envLeft - 1
    /\ UNCHANGED <<status, statusDisk, journal, fs, fsDisk, dirsDisk, crashes, edited, escape, procs>>

EnvStageDir(i) ==                  \* a folder appears at the staging name recorded in "begin"
    /\ "stagename" \in EnvKinds /\ envLeft > 0 /\ fwd[i] = "mkdir" /\ ~marked
    /\ dirs[Stage[i]] = None /\ IsDir(Parent[Stage[i]])
    /\ \A n \in envNames : n[1] # Stage[i]
    /\ dirs' = [dirs EXCEPT ![Stage[i]] = EnvId(Stage[i])]
    /\ envNames' = envNames \cup {<<Stage[i], EnvId(Stage[i])>>} /\ envFresh' = envFresh \cup {<<Stage[i], EnvId(Stage[i])>>}
    /\ envLeft' = envLeft - 1
    /\ UNCHANGED <<status, statusDisk, journal, fs, fsDisk, dirsDisk, crashes, edited, escape, procs>>

EnvLink(f) ==                      \* the user hard-links a file at its destination
    /\ "link" \in EnvKinds /\ envLeft > 0 /\ InRoot(Dst[f]) /\ fs[Dst[f]] = None
    /\ IsDir(Parent[Dst[f]]) /\ fs[Src[f]] = f
    /\ fs' = [fs EXCEPT ![Dst[f]] = f]
    /\ envNames' = envNames \cup {<<Dst[f], f>>} /\ envFresh' = envFresh \cup {<<Dst[f], f>>} /\ envLeft' = envLeft - 1
    /\ UNCHANGED <<status, statusDisk, journal, fsDisk, dirs, dirsDisk, crashes, edited, escape, procs>>

EnvEdit(f) ==                      \* a file's size or mtime changes
    /\ "edit" \in EnvKinds /\ envLeft > 0 /\ f \notin edited
    /\ edited' = edited \cup {f} /\ envLeft' = envLeft - 1
    /\ UNCHANGED <<status, statusDisk, journal, tree, crashes, envNames, escape, procs>>

EnvRemoveFolder ==                 \* the emptied original folder is deleted
    /\ "rmdir" \in EnvKinds /\ envLeft > 0 /\ dirs["src"] # None /\ Empty("src")
    /\ dirs' = [dirs EXCEPT !["src"] = None] /\ envLeft' = envLeft - 1
    /\ UNCHANGED <<status, statusDisk, journal, fs, fsDisk, dirsDisk, envFresh, crashes, edited, envNames, escape, procs>>

Env == \/ \E p \in FilePaths : EnvCreate(p)
       \/ \E d \in Folders : EnvMkdir(d)
       \/ \E i \in 1..2 : EnvStageDir(i)
       \/ \E f \in Files : EnvLink(f) \/ EnvEdit(f)
       \/ EnvRemoveFolder

-----------------------------------------------------------------------------

Step(p) ==
    \/ ApplyLoad(p) \/ ApplyValidate(p) \/ ApplyJournal(p) \/ ApplyMarkApplying(p)
    \/ ApplyMarkApplyingSync(p) \/ ApplyStep(p) \/ ApplyStage(p) \/ ApplyStaged(p)
    \/ ApplySync(p) \/ ApplyMarkApplied(p) \/ ApplyMarkAppliedSync(p) \/ ApplyDeleteJournal(p)
    \/ JournalStep(p)
    \/ RbRead(p) \/ RbMark(p) \/ Rb(p) \/ RbRmdir(p) \/ RbUnstage(p) \/ RbUnstageRmdir(p) \/ RbSync(p) \/ RbRolledBack(p)
    \/ RbMarkPreview(p) \/ RbMarkPreviewSync(p) \/ RbDeleteJournal(p)
    \/ UndoLoad(p) \/ UndoCheck(p) \/ UndoJournal(p) \/ UndoMarkUndoing(p)
    \/ UndoMarkUndoingSync(p) \/ Undo(p) \/ UndoFolder(p) \/ UndoRmdir(p) \/ UndoSync(p)
    \/ UndoMarkUndone(p) \/ UndoMarkUndoneSync(p) \/ UndoDeleteJournal(p)

Init ==
    /\ status = "preview" /\ statusDisk = "preview"
    /\ jkind = None /\ tail = None /\ marked = FALSE
    /\ fwd = [i \in 1..N |-> None] /\ staged = [i \in 1..2 |-> None]
    /\ back = [i \in FirstMove..N |-> None]
    /\ fs = [p \in FilePaths |-> IF p = "src/a" THEN "a" ELSE IF p = "src/b" THEN "b" ELSE None]
    /\ dirs = [d \in DirPaths |-> IF d = "src" THEN "orig:src" ELSE None]
    /\ fsDisk = fs /\ dirsDisk = dirs /\ envFresh = {}
    /\ edited = {} /\ envNames = {} /\ envLeft = EnvBudget /\ crashes = 0
    /\ escape \in IF Tampered THEN BOOLEAN ELSE {FALSE}
    /\ lock = {} /\ pc = [p \in Procs |-> "idle"] /\ ret = [p \in Procs |-> None]
    /\ k = [p \in Procs |-> 0] /\ resume = [p \in Procs |-> FALSE] /\ todo = [p \in Procs |-> {}]

Next ==
    \/ \E p \in Procs : StartApply(p) \/ StartUndo(p) \/ Step(p) \/ Crash(p) \/ Interrupt(p)
    \/ PowerLoss \/ Writeback \/ Env

\* The user keeps rerunning both jfo apply and jfo undo; a started command
\* runs unless it is killed.
Fairness == \A p \in Procs : WF_vars(Step(p)) /\ SF_vars(StartApply(p)) /\ SF_vars(StartUndo(p))

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------

TypeOK ==
    /\ status \in Statuses /\ statusDisk \in Statuses /\ Status \in Statuses
    /\ jkind \in {None, "apply", "undo", "other"}
    /\ \A p \in Procs : k[p] \in 0..N+1

\* f is at p, and every other name for it is one the user made.
OnlyAt(f, p) == fs[p] = f /\ \A q \in FilePaths \ {p} : fs[q] = f => <<q, f>> \in envNames
\* No folder JFO created (planned or staging) is left empty. One that holds an
\* outside process's file may stay.
NothingLeft == \A d \in DirPaths : dirs[d] \in {JfoId(x) : x \in Folders} => ~Empty(d)

NoFileLost == \A f \in Files : Reachable(f)
NoClobber == \A n \in envNames : IF n[1] \in DirPaths THEN dirs[n[1]] = n[2] ELSE fs[n[1]] = n[2]
Containment == \A p \in FilePaths : ~InRoot(p) => fs[p] = None
ApplyAtomicity ==
    /\ Status = "preview" => (\A f \in Files : OnlyAt(f, Src[f])) /\ NothingLeft
    /\ Status = "applied" => (\A f \in Files : OnlyAt(f, Dst[f])) /\ \A d \in Folders : dirs[d] = JfoId(d)
UndoRestores == Status = "undone" => (\A f \in Files : OnlyAt(f, Src[f])) /\ NothingLeft

\* _roll_back refuses for good: a moved file's source folder is gone, its
\* source path holds something else, or the file is at neither name.
RollbackRefuses ==
    \E i \in FirstMove..N :
        LET src == Steps[i].src  r == fwd[i] IN
        /\ r # None /\ fs[src] # r
        /\ \/ ~RealParents(src)
           \/ fs[src] # None
           \/ fs[Steps[i].tgt] # r

\* undo refuses for good: a file not yet home has lost its original folder,
\* its original path is taken, it was edited, or it is not at its destination.
UndoRefuses ==
    \E i \in FirstMove..N :
        LET f == FileOf[i] IN
        /\ fs[Src[f]] # f
        /\ \/ ~RealParents(Src[f])
           \/ fs[Src[f]] # None
           \/ f \in edited
           \/ fs[Dst[f]] # f

Dead == \A p \in Procs : pc[p] = "idle"              \* no JFO process is running
RollbackFinishes == Status = "applying" /\ Dead ~> (Status = "preview" \/ RollbackRefuses)
UndoFinishes == Status = "undoing" ~> (Status = "undone" \/ UndoRefuses)
=============================================================================
