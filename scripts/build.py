#!/usr/bin/env python3
"""Build helper for the Zephyr PLC Modbus app (board: native_sim).

The toolchain (west, Zephyr, the SDK and its venv) lives inside WSL, so this
script works in two situations:

  * started from Windows -> the command is delegated to WSL via `wsl -e bash`
  * started inside WSL   -> west is invoked directly

Usage:
    py scripts\\build.py build     # configure + compile
    py scripts\\build.py run       # build if needed, then run the simulator
    py scripts\\build.py clean     # remove the build directory

On Windows `py` is used because the `python` alias may be a Microsoft Store
stub. Inside WSL use `python3 scripts/build.py ...`.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = PROJECT_ROOT / "app"
BUILD_DIR = APP_DIR / "build"

# 64-bit variant: avoids the 32-bit (multilib) host libraries the default
# native_sim target needs. This is the same board CI builds.
BOARD = "native_sim/native/64"

# The venv created by Zephyr's getting-started guide. The first existing
# candidate wins; both are relative to the WSL home directory.
VENV_CANDIDATES = (
    "zephyrproject/.venv",
    ".venv",
)

ON_WINDOWS = os.name == "nt"


def to_wsl_path(path: Path) -> str:
    """Convert a Windows path to its WSL /mnt/<drive>/... equivalent."""
    text = str(path).replace("\\", "/")
    if len(text) > 1 and text[1] == ":":
        return "/mnt/{}{}".format(text[0].lower(), text[2:])
    return text


def bash_prelude() -> str:
    """Shell snippet that activates the Zephyr venv and enters the workspace."""
    candidates = " ".join('"$HOME/{}"'.format(c) for c in VENV_CANDIDATES)
    return """
set -e

VENV=""
for candidate in {candidates}; do
    if [ -f "$candidate/bin/activate" ]; then
        VENV="$candidate"
        break
    fi
done

if [ -z "$VENV" ]; then
    echo "ERROR: no Zephyr venv found. Looked for:" >&2
    for candidate in {candidates}; do
        echo "  $candidate" >&2
    done
    echo "Create one with the Zephyr getting-started guide, or install west there." >&2
    exit 1
fi

# shellcheck disable=SC1091
. "$VENV/bin/activate"

# The west workspace root is the directory that owns .west (usually $HOME).
WORKSPACE="$HOME"
if [ ! -d "$WORKSPACE/.west" ]; then
    WORKSPACE="$(west topdir 2>/dev/null || true)"
fi
if [ -z "$WORKSPACE" ] || [ ! -d "$WORKSPACE/.west" ]; then
    echo "ERROR: no west workspace (.west) found. Run 'west init' first." >&2
    exit 1
fi
cd "$WORKSPACE"
""".format(candidates=candidates)


def run_bash(script: str) -> int:
    """Run a bash script, transparently delegating to WSL on Windows."""
    if ON_WINDOWS:
        # Pass the script through a temp file to avoid quoting problems.
        handle, tmp_name = tempfile.mkstemp(suffix=".sh")
        try:
            with os.fdopen(handle, "w", newline="\n") as tmp:
                tmp.write(script)
            wsl_script = to_wsl_path(Path(tmp_name))
            cmd = ["wsl", "-e", "bash", wsl_script]
            return subprocess.run(cmd).returncode
        finally:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return subprocess.run(["bash", "-c", script]).returncode


def build_cmd(extra: str = "") -> str:
    return (
        bash_prelude()
        + '\nwest build -p always -b {board} -d "{build}" -s "{app}" {extra}\n'.format(
            board=BOARD,
            build=to_wsl_path(BUILD_DIR),
            app=to_wsl_path(APP_DIR),
            extra=extra,
        )
    )


def do_build() -> int:
    return run_bash(build_cmd())


def do_run() -> int:
    # `-t run` builds first when necessary, then starts the simulator.
    return run_bash(build_cmd("-t run"))


def do_clean() -> int:
    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
        print("Removed {}".format(BUILD_DIR))
    else:
        print("Nothing to clean ({} does not exist)".format(BUILD_DIR))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build helper for the Zephyr PLC Modbus app ({})".format(BOARD)
    )
    parser.add_argument(
        "command",
        choices=["build", "run", "clean"],
        help="build: compile; run: compile and start; clean: delete build dir",
    )
    args = parser.parse_args()

    if args.command == "build":
        return do_build()
    if args.command == "run":
        return do_run()
    return do_clean()


if __name__ == "__main__":
    sys.exit(main())
