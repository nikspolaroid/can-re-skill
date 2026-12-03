#!/usr/bin/env bash
# Launcher: runs one of this skill's scripts with the project's virtualenv.
#   run.sh survey.py --trace log.csv ...
# Finds the venv by resolving this file's real location (works through the
# ~/.claude/skills symlink). Override with CANRE_PYTHON=/path/to/python.
set -euo pipefail
src="${BASH_SOURCE[0]}"
while [ -L "$src" ]; do
  dir="$(cd -P "$(dirname "$src")" && pwd)"
  src="$(readlink "$src")"
  [[ "$src" != /* ]] && src="$dir/$src"
done
SCRIPTS="$(cd -P "$(dirname "$src")" && pwd)"
PROJECT="$(cd "$SCRIPTS/../../.." && pwd)"
PY="${CANRE_PYTHON:-$PROJECT/.venv/bin/python}"
if [ ! -x "$PY" ]; then
  echo "No virtualenv at $PROJECT/.venv. One-time setup:" >&2
  echo "  cd \"$PROJECT\" && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi
script="$1"; shift
exec "$PY" "$SCRIPTS/$script" "$@"
