#!/usr/bin/env bash
# Reproduce issue #8 in one command.
#
# Installs the pinned pre-fix voting suite (commit d3fadc5) and the deep check's deps into a
# throwaway virtual environment, then runs repro/reproduce_issue8.py against it. You should
# see readykeyper's deep check report the keyper's share present yet WARN "not bootstrapped"
# (exit code 2), a stale-token call get 503, and the count abandoned with no result -- the
# issue #8 fault, on the suite's own code.
#
#   bash repro/verify_issue8.sh
#
# Needs python3 (3.11+) and, the first time, network access to install the pinned packages.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
venv="$tmp/venv"
echo "== installing the pre-fix suite (d3fadc5) + pinned deps (one-time, into a temp venv)"
python3 -m venv "$venv"
"$venv/bin/python" -m pip install --quiet --upgrade pip
"$venv/bin/pip" install --quiet -r "$root/requirements.txt"
echo "== running repro/reproduce_issue8.py"
echo
set +e
"$venv/bin/python" "$root/repro/reproduce_issue8.py" "$@"
code=$?
set -e
exit $code
