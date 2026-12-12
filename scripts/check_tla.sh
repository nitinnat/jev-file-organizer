#!/usr/bin/env bash
# Model-check specs/PlanLifecycle.tla with TLC.
#   scripts/check_tla.sh            check specs/PlanLifecycle.cfg; non-zero exit on any violation
#   scripts/check_tla.sh --mutants  confirm every deliberate bug is still caught
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
sha=f2f243b0a8207e164e7291ef14d0c1fae7be9c7ff00f3b613a72fc407ac4e22a
url=https://github.com/tlaplus/tlaplus/releases/download/v1.8.0/tla2tools.jar
cache=${XDG_CACHE_HOME:-$HOME/.cache}/jfo/tla2tools-1.8.0.jar
jar=${TLA_JAR:-}
if [[ -z $jar ]]; then
  jar=$cache
  [[ -f /opt/tla/tla2tools.jar ]] && jar=/opt/tla/tla2tools.jar
fi

if [[ ! -f $jar ]]; then
  mkdir -p "$(dirname "$jar")"
  curl -fsSL -o "$jar.part" "$url"
  mv "$jar.part" "$jar"
fi
actual=$( (command -v sha256sum >/dev/null && sha256sum "$jar" || shasum -a 256 "$jar") | cut -d" " -f1)
[[ $actual == "$sha" ]] || { echo "tla2tools.jar sha256 mismatch: $actual" >&2; exit 2; }

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp "$root/specs/PlanLifecycle.tla" "$work/"

tlc() {
  (cd "$work" && java -XX:+UseParallelGC -cp "$jar" tlc2.TLC -workers auto -deadlock \
    -noGenerateSpecTE -metadir "$work/states" -config "$1" PlanLifecycle.tla)
}

if [[ ${1:-} != --mutants ]]; then
  tlc "$root/specs/PlanLifecycle.cfg"
  exit
fi

# mutants | constant overrides (;-separated) | property that must fail
mutants=(
  'rename_replace|Faults = {};EnvKinds = {"create"}|INVARIANT NoClobber'
  'folder_by_name|Faults = {};EnvKinds = {"mkdir"}|INVARIANT NoClobber'
  'folder_rmtree|Faults = {};EnvKinds = {"create"}|INVARIANT NoClobber'
  'folder_rmtree undo_ignores_errors|Faults = {};EnvKinds = {"rmdir"}|INVARIANT NoFileLost'
  'undo_skip_on_existence|Faults = {};EnvKinds = {"create"}|INVARIANT UndoRestores'
  'undo_ignores_errors|Faults = {};EnvKinds = {"rmdir"}|INVARIANT UndoRestores'
  'undo_no_resume_skip|Procs = {"p1"};Faults = {"kill"};EnvKinds = {}|PROPERTY UndoFinishes'
  'no_touched_sync|Faults = {"power-loss"};EnvKinds = {}|INVARIANT ApplyAtomicity'
  'rollback_after_applied|Faults = {"ctrl-c"};EnvKinds = {}|INVARIANT ApplyAtomicity'
  'status_no_dir_fsync|Faults = {"power-loss"};EnvKinds = {}|INVARIANT ApplyAtomicity'
  'no_resolve_guard|Faults = {};EnvKinds = {}|INVARIANT Containment'
  'no_lock|Faults = {};EnvKinds = {}|INVARIANT ApplyAtomicity'
)
variant() {  # variant NAME MUTANT-SET OVERRIDES PROPERTY: write a config, print its path
  local cfg="$work/$1.cfg" pair pairs
  grep -v -E '^(INVARIANTS|PROPERTIES)' "$root/specs/PlanLifecycle.cfg" >"$cfg"
  IFS=';' read -ra pairs <<<"Mutants = $2;$3"
  for pair in "${pairs[@]}"; do
    sed -i.bak "s|^\( *${pair%% = *} = \).*|\1${pair#* = }|" "$cfg"
  done
  echo "$4" >>"$cfg"
  echo "$cfg"
}

# Each mutant must break its property on a configuration where the code itself keeps it.
failed=0
for row in "${mutants[@]}"; do
  IFS='|' read -r names overrides property <<<"$row"
  set=$(printf '"%s", ' $names)
  label=${names// /+}
  violated="(Invariant|Temporal property) ${property#* } (is|was) violated"
  if (tlc "$(variant "$label-control" "{}" "$overrides" "$property")" || true) | grep -E "$violated" >/dev/null; then
    echo "CONTROL  $label: the code itself breaks ${property#* } here" >&2
    failed=1
  elif (tlc "$(variant "$label" "{${set%, }}" "$overrides" "$property")" || true) | grep -E "$violated" >/dev/null; then
    echo "caught   $label by ${property#* }"
  else
    echo "MISSED   $label: ${property#* } did not fail" >&2
    failed=1
  fi
done
exit $failed
