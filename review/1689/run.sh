#!/bin/bash
# Closed-loop scenarios for the soft battery reserve (#1689).
# usage: EOS=/path/to/EOS-checkout VENV=/path/to/venv ./run.sh <test file or node id> [pytest args]
# Output tables go to ./out (override with RESERVE_OUT).
set -e
D=$(cd "$(dirname "$0")" && pwd)
: "${EOS:?set EOS to the EOS checkout}"; : "${VENV:?set VENV to a venv with EOS dev deps}"
mkdir -p "${RESERVE_OUT:-$D/out}"
cd "$D"
HOME=$(mktemp -d) PYTHONPATH="$EOS/src:$EOS/tests:$D" "$VENV/bin/python" -m pytest -p conftest -c "$EOS/pyproject.toml" --rootdir "$D" -q -s -p no:cacheprovider -p no:warnings "$@"
