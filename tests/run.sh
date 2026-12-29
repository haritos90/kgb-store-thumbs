#!/usr/bin/env bash
# Offline automated test suite for kgb-store-thumbs.
# Usage: bash tests/run.sh
set -u

root=$(cd "$(dirname "$0")/.." && pwd)
passed=0
failed=0

ok() { passed=$((passed + 1)); echo "ok - $1"; }
bad() { failed=$((failed + 1)); echo "not ok - $1"; [ -z "${2:-}" ] || echo "    $2"; }

run_step() {
  local label=$1
  shift
  local out
  if out=$("$@" 2>&1); then
    ok "$label"
  else
    bad "$label" "$out"
  fi
}

run_step "tests/run.sh is valid bash" bash -n "$root/tests/run.sh"

if command -v ruff > /dev/null 2>&1; then
  run_step "ruff check passes with zero warnings" ruff check "$root/scripts" "$root/tests"
else
  bad "ruff is installed and available on PATH" "ruff not found"
fi

run_step "python3 -I -B -m unittest discover -s tests" \
  python3 -I -B -m unittest discover -s "$root/tests" -t "$root"

echo
echo "$passed passed, $failed failed"
[ "$failed" -eq 0 ]
