#!/usr/bin/env bash
# Model-check specs/PlanLifecycle.tla with TLC.
#   scripts/check_tla.sh            check specs/PlanLifecycle.cfg: invariants with its processes,
#                                   liveness with one (the flock serialises JFO processes);
#                                   non-zero exit on any violation
#   scripts/check_tla.sh --mutants  confirm every deliberate bug is still caught
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
sha=f2f243b0a8207e164e7291ef14d0c1fae7be9c7ff00f3b613a72fc407ac4e22a
url=https://github.com/tlaplus/tlaplus/releases/download/v1.8.0/tla2tools.jar

sha256() { (command -v sha256sum >/dev/null && sha256sum "$1" || shasum -a 256 "$1") | cut -d" " -f1; }

if [[ -n ${TLA_JAR:-} ]]; then
  [[ -f $TLA_JAR ]] || { echo "TLA_JAR does not exist: $TLA_JAR" >&2; exit 2; }
  jar=$(cd "$(dirname "$TLA_JAR")" && pwd)/$(basename "$TLA_JAR")
elif [[ -f /opt/tla/tla2tools.jar ]]; then
  jar=/opt/tla/tla2tools.jar
else
  jar=${XDG_CACHE_HOME:-$HOME/.cache}/jfo/tla2tools-1.8.0.jar
  if [[ ! -f $jar ]]; then
    mkdir -p "$(dirname "$jar")"
    part=$(mktemp "$jar.XXXXXX")
    trap 'rm -f "$part"' EXIT
    curl -fsSL -o "$part" "$url"
    [[ $(sha256 "$part") == "$sha" ]] || { echo "downloaded tla2tools.jar has the wrong sha256" >&2; exit 2; }
    mv "$part" "$jar"
  fi
fi
[[ $(sha256 "$jar") == "$sha" ]] || { echo "tla2tools.jar sha256 mismatch: $jar" >&2; exit 2; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp "$root/specs/PlanLifecycle.tla" "$work/"

tlc() {
  (cd "$work" && java -XX:+UseParallelGC -cp "$jar" tlc2.TLC -workers auto -deadlock \
    -noGenerateSpecTE -metadir "$work/states" -config "$1" PlanLifecycle.tla)
}

# mutants | constant overrides (;-separated) | property that must fail
mutants=(
  'rename_replace|Faults = {};EnvKinds = {"create"}|INVARIANT NoClobber'
  'folder_by_name|Faults = {};EnvKinds = {"mkdir"}|INVARIANT NoClobber'
  'folder_rmtree|Faults = {};EnvKinds = {"create"}|INVARIANT NoClobber'
  'folder_rmtree undo_ignores_errors|Faults = {};EnvKinds = {"rmdir"}|INVARIANT NoFileLost'
  'undo_skip_on_existence|Faults = {};EnvKinds = {"create"}|INVARIANT UndoRestores'
  'undo_ignores_errors|Faults = {};EnvKinds = {"rmdir"}|INVARIANT UndoRestores'
  'undo_no_resume_skip|Procs = {"p1"};Faults = {"kill"};EnvKinds = {}|PROPERTY UndoFinishes'
  'rollback_no_resume|Procs = {"p1"};Faults = {"kill"};EnvKinds = {}|PROPERTY RollbackFinishes'
  'no_touched_sync|Faults = {"power-loss"};EnvKinds = {}|INVARIANT ApplyAtomicity'
  'rollback_after_applied|Faults = {"ctrl-c"};EnvKinds = {}|INVARIANT ApplyAtomicity'
  'status_no_dir_fsync|Faults = {"power-loss"};EnvKinds = {}|INVARIANT ApplyAtomicity'
  'no_resolve_guard|Faults = {};EnvKinds = {}|INVARIANT Containment'
  'no_lock|Faults = {};EnvKinds = {}|INVARIANT ApplyAtomicity'
)

variant() {  # variant NAME MUTANT-SET OVERRIDES PROPERTY: write a config, print its path; empty MUTANT-SET keeps the config's
  local cfg="$work/$1.cfg" pair pairs
  grep -v -E '^(INVARIANTS|PROPERTIES)' "$root/specs/PlanLifecycle.cfg" >"$cfg"
  IFS=';' read -ra pairs <<<"${2:+Mutants = $2};$3"
  for pair in "${pairs[@]}"; do
    [[ -n $pair ]] || continue
    grep -q "^ *${pair%% = *} = " "$cfg" || { echo "no constant ${pair%% = *} in the config" >&2; exit 2; }
    sed -i.bak "s|^\( *${pair%% = *} = \).*|\1${pair#* = }|" "$cfg"
  done
  echo "$4" >>"$cfg"
  echo "$cfg"
}

run() {  # run CONFIG: set $out and $code from one TLC run
  code=0
  out=$(tlc "$1" 2>&1) || code=$?
}

if [[ ${1:-} != --mutants ]]; then
  cfg="$root/specs/PlanLifecycle.cfg"
  tlc "$(variant safety "" "" "$(grep '^INVARIANTS' "$cfg")")"
  tlc "$(variant liveness "" 'Procs = {"p1"}' "$(grep '^PROPERTIES' "$cfg")")"
  exit
fi

# Each mutant must break its property, on a setting where the code keeps it.
# TLC exits 0 when every property holds, 12 for a broken invariant, 13 for a broken temporal property.
failed=0
for row in "${mutants[@]}"; do
  IFS='|' read -r names overrides property <<<"$row"
  set=$(printf '"%s", ' $names)
  label=${names// /+}
  name=${property#* }
  expected=$([[ $property == INVARIANT* ]] && echo 12 || echo 13)
  run "$(variant "$label-control" "{}" "$overrides" "$property")"
  if [[ $code != 0 ]]; then
    printf 'CONTROL  %s: TLC exited %s on the unmutated code\n%s\n' "$label" "$code" "$out" >&2
    failed=1
    continue
  fi
  run "$(variant "$label" "{${set%, }}" "$overrides" "$property")"
  if [[ $code == "$expected" ]] && grep -E "(Invariant|Temporal property) $name (is|was) violated" <<<"$out" >/dev/null; then
    echo "caught   $label by $name"
  else
    printf 'MISSED   %s: expected exit %s naming %s, got exit %s\n%s\n' "$label" "$expected" "$name" "$code" "$out" >&2
    failed=1
  fi
done
exit $failed
