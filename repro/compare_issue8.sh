#!/usr/bin/env bash
# Compare issue #8 before and after the fix, in one command.
#
# Installs the voting suite at the pre-fix commit (d3fadc5) and at the fixed commit (a612db8,
# the suite's main after PR #7 + #9) into two throwaway virtual environments, runs the same
# repro/reproduce_issue8.py against each, and prints the two outcomes side by side.
#
#   bash repro/compare_issue8.sh
#
# Needs python3 (3.11+) and, the first time, network access to install the pinned packages.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

run_one() {  # $1 = requirements file, $2 = venv name
  local venv="$tmp/$2"
  python3 -m venv "$venv"
  "$venv/bin/python" -m pip install --quiet --upgrade pip >/dev/null
  "$venv/bin/pip" install --quiet -r "$1" >/dev/null
  "$venv/bin/python" "$root/repro/reproduce_issue8.py" --summary || true
}

echo "Issue #8, reproduced on the suite's own code before and after the fix."
echo "Each line is one run of repro/reproduce_issue8.py against that suite commit:"
echo
printf 'PAST     '; run_one "$root/requirements.txt" past
printf 'PRESENT  '; run_one "$root/repro/requirements-issue8-fixed.txt" present
echo
echo "In both, readykeyper's deep check flags the keyper that holds its share but is not"
echo "bootstrapped (exit 2). On the pre-fix code the count is abandoned; on the fixed code the"
echo "coordinator re-installs the token and the count tallies [6, 15, 0]."
