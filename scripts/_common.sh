#!/usr/bin/env bash
# Shared setup for the shell check scripts.
#
# Sourced, not executed: `source scripts/_common.sh`.
#
# Resolves the repository root from this file's own location and picks a Python
# interpreter that can actually import pymodbus. Hardcoding either one -- an
# absolute path to a developer's checkout, or a personal virtualenv -- works on
# exactly one machine and breaks CI, where the checkout lives elsewhere and the
# interpreter is whatever the runner set up.

# Repository root: the parent of the directory holding this file.
_COMMON_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$_COMMON_DIR/.." && pwd)"
cd "$REPO" || { echo "cannot enter $REPO" >&2; exit 1; }

# Candidate interpreters, in order of preference. None is required to exist:
# whatever is first and usable wins.
_candidates=()
[ -n "${PYTHON:-}" ] && _candidates+=("$PYTHON")
_candidates+=(python3 python)
[ -x "$REPO/.venv/bin/python3" ] && _candidates+=("$REPO/.venv/bin/python3")
[ -x "$HOME/zephyrproject/.venv/bin/python3" ] && \
    _candidates+=("$HOME/zephyrproject/.venv/bin/python3")

_resolve() {
    # $1: "with pymodbus" to require the module, "any" to accept the first
    # interpreter that merely runs.
    local want="$1" cand
    for cand in "${_candidates[@]}"; do
        command -v "$cand" >/dev/null 2>&1 || [ -x "$cand" ] || continue
        if [ "$want" = "any" ]; then
            echo "$cand"
            return 0
        fi
        if "$cand" -c "import pymodbus" >/dev/null 2>&1; then
            echo "$cand"
            return 0
        fi
    done
    return 1
}

# An explicit PYTHON always wins: the caller asked for that interpreter
# specifically, so it is not second-guessed even if it lacks pymodbus (the
# scripts that need the module report that themselves).
if [ -n "${PYTHON:-}" ] && { command -v "$PYTHON" >/dev/null 2>&1 || [ -x "$PYTHON" ]; }; then
    PY="$PYTHON"
else
    # Otherwise prefer an interpreter with pymodbus: the Modbus tests need it,
    # and the other checks work fine on it too. Falling back keeps the checks
    # that do not need pymodbus runnable on a bare system.
    if ! PY="$(_resolve "with-pymodbus")"; then
        if ! PY="$(_resolve "any")"; then
            echo "no Python interpreter found (set PYTHON=... to choose one)" >&2
            exit 1
        fi
        echo "note: no interpreter with pymodbus found; using $PY" >&2
    fi
fi

export REPO PY
