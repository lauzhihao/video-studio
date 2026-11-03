#!/usr/bin/env bash
# Synchronize complete skill trees from .claude/skills to the other harnesses.
# .claude is the only editable authority; generated copies are byte-for-byte mirrors.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SKILLS=(sm stickman stickman-long jev)
HARNESSES=(.agents .codex .gemini)
MODE=sync
case "${1:-}" in
  "") ;;
  --check) MODE=check ;;
  --help|-h)
    echo "Usage: reference/sync-skill.sh [--check]"
    echo "Default: sync complete skill trees from .claude/skills and verify all copies."
    echo "--check: read-only exact relative file-set and content comparison."
    exit 0
    ;;
  *) echo "Unknown argument: $1" >&2; exit 2 ;;
esac

TMP="$(mktemp -d "$ROOT/.sync-skill.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

list_files() {
  local dir="$1"
  (cd "$dir" && find . -type f -not -path '*/node_modules/*' -print | sed 's#^./##' | LC_ALL=C sort)
}

verify_one() {
  local name="$1" src="$ROOT/.claude/skills/$1" expected="$TMP/$1.expected" status=0
  if [ ! -d "$src" ]; then
    echo "ERROR: missing authority .claude/skills/$name" >&2
    return 1
  fi
  list_files "$src" > "$expected"
  for h in "${HARNESSES[@]}"; do
    local dst="$ROOT/$h/skills/$name" actual="$TMP/$name.$h.actual"
    if [ ! -d "$dst" ]; then
      echo "DRIFT: missing $h/skills/$name"
      status=1
      continue
    fi
    list_files "$dst" > "$actual"
    if ! diff -u "$expected" "$actual" >/dev/null; then
      echo "FILE-SET DRIFT: $h/skills/$name"
      diff -u "$expected" "$actual" || true
      status=1
    fi
    while IFS= read -r rel; do
      [ -n "$rel" ] || continue
      if [ ! -f "$dst/$rel" ]; then
        echo "MISSING: $h/skills/$name/$rel"
        status=1
      elif ! cmp -s "$src/$rel" "$dst/$rel"; then
        echo "CONTENT DRIFT: $h/skills/$name/$rel"
        status=1
      fi
    done < "$expected"
    if find "$dst" -type l -print -quit | grep -q .; then
      echo "UNKNOWN SYMLINK: $h/skills/$name (inspect before cleanup)"
      status=1
    fi
  done
  return "$status"
}

preflight_extras() {
  local name="$1" src="$ROOT/.claude/skills/$1" expected="$TMP/$1.expected" unknown=0
  list_files "$src" > "$expected"
  for h in "${HARNESSES[@]}"; do
    local dst="$ROOT/$h/skills/$name" actual="$TMP/$name.$h.actual" extras="$TMP/$name.$h.extra"
    [ -d "$dst" ] || continue
    list_files "$dst" > "$actual"
    comm -13 "$expected" "$actual" > "$extras"
    while IFS= read -r rel; do
      [ -n "$rel" ] || continue
      local mirrored=1 other other_dst
      for other in "${HARNESSES[@]}"; do
        [ "$other" = "$h" ] && continue
        other_dst="$ROOT/$other/skills/$name"
        if [ ! -f "$other_dst/$rel" ] || ! cmp -s "$dst/$rel" "$other_dst/$rel"; then
          mirrored=0
          break
        fi
      done
      if [ "$mirrored" -eq 1 ]; then
        echo "STALE GENERATED COPY: $h/skills/$name/$rel (identical in all harness copies; will remove during sync)"
      else
        echo "UNKNOWN EXTRA: $h/skills/$name/$rel (left untouched; resolve before sync)" >&2
        unknown=1
      fi
    done < "$extras"
    if find "$dst" -type l -print -quit | grep -q .; then
      echo "UNKNOWN SYMLINK: $h/skills/$name (left untouched; resolve before sync)" >&2
      unknown=1
    fi
  done
  return "$unknown"
}

verify_all() {
  local overall=0 name
  for name in "${SKILLS[@]}"; do
    if verify_one "$name"; then
      echo "OK: $name file sets and contents match across all harnesses"
    else
      overall=1
    fi
  done
  return "$overall"
}

if [ "$MODE" = check ]; then
  verify_all
  exit $?
fi

# Preflight every skill before mutating any mirror. Only an extra file that exists
# byte-identically in all three generated copies is considered a stale mirror file.
PREFLIGHT=0
for name in "${SKILLS[@]}"; do
  if ! preflight_extras "$name"; then PREFLIGHT=1; fi
done
if [ "$PREFLIGHT" -ne 0 ]; then
  echo "Sync stopped: resolve unknown local files or symlinks first." >&2
  exit 1
fi

for name in "${SKILLS[@]}"; do
  src="$ROOT/.claude/skills/$name"
  list_files "$src" > "$TMP/$name.expected"
  for h in "${HARNESSES[@]}"; do
    dst="$ROOT/$h/skills/$name"
    mkdir -p "$dst"
    actual="$TMP/$name.$h.actual"
    list_files "$dst" > "$actual"
    comm -13 "$TMP/$name.expected" "$actual" > "$TMP/$name.$h.stale"
    while IFS= read -r rel; do
      [ -n "$rel" ] || continue
      rm "$dst/$rel"
      echo "REMOVED STALE MIRROR: $h/skills/$name/$rel"
    done < "$TMP/$name.$h.stale"
    cp -R "$src/." "$dst/"
    echo "SYNCED: $h/skills/$name"
  done
done
verify_all
