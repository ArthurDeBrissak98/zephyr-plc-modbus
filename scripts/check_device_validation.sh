#!/usr/bin/env bash
# Prove devices_validate() rejects an overlapping device table.
#
# The shipped table (bases 0 and 10) is valid, so the check is exercised by
# temporarily adding a third device whose window overlaps Pump-1's command
# register. The firmware must refuse to boot (k_panic) instead of serving
# aliased registers. The original file is always restored.
set -u

REPO=/mnt/c/Users/arthu/Desktop/zephyr-plc-modbus
cd "$REPO" || exit 1
PY="$HOME/zephyrproject/.venv/bin/python3"
SRC=app/src/devices.c
BACKUP=$(mktemp)
cp "$SRC" "$BACKUP"

restore() {
    cp "$BACKUP" "$SRC"
    rm -f "$BACKUP"
    echo "(restored $SRC)"
    # The build directory now holds the deliberately-broken firmware, so it
    # must be rebuilt from the restored source before anything else uses it.
    if [ -n "${NEEDS_CLEAN_REBUILD:-}" ]; then
        echo "(rebuilding the clean firmware)"
        python3 scripts/build.py build > /tmp/clean_rebuild.log 2>&1 \
            && echo "(clean rebuild OK)" \
            || { echo "(CLEAN REBUILD FAILED - see /tmp/clean_rebuild.log)"; tail -20 /tmp/clean_rebuild.log; }
    fi
}
trap restore EXIT

echo "=== injecting an overlapping device (reg_base 3 collides with Pump-1 base 0 window 0..5) ==="
"$PY" - "$SRC" <<'PYEOF'
import sys
path = sys.argv[1]
src = open(path).read()

marker = """	{
		.id = 1,
		.name = "Valve-1","""
inject = """	{
		.id = 99,
		.name = "Overlap-99",
		.type = APP_DEVICE_TYPE_VALVE,
		.reg_base = 3,
		.ramp_up = 1.0f,
		.ramp_down = 1.0f,
		.coast_down = 1.0f,
		.overspeed_limit = 0.0f,
	},
""" + marker

assert marker in src, "marker not found"
open(path, "w").write(src.replace(marker, inject, 1))
print("injected overlapping device")
PYEOF

echo
echo "=== building with the overlapping table (expect a build, then a panic at boot) ==="
set -o pipefail
python3 scripts/build.py build > /tmp/overlap_build.log 2>&1
BUILD=$?
echo "BUILD_EXIT=$BUILD"
if [ $BUILD -ne 0 ]; then
    echo "FAIL: could not build the modified firmware"
    tail -20 /tmp/overlap_build.log
    exit 1
fi

# From here on app/build holds the deliberately-broken firmware, so the trap
# must rebuild it from the restored source no matter how this script exits.
NEEDS_CLEAN_REBUILD=1

echo
echo "=== running it: the firmware must refuse to start ==="
timeout 10 ./app/build/zephyr/zephyr.exe > /tmp/overlap_run.log 2>&1
RC=$?
echo "RUN_EXIT=$RC (124 = still running = BAD; non-zero = halted = expected)"

echo
echo "=== validation message ==="
tr -d '\000' < /tmp/overlap_run.log | grep -a -E "overlapping|share reg_base|FATAL|panic|PANIC" | head -10

echo
if grep -aq -E "overlapping register windows" /tmp/overlap_run.log; then
    echo "RESULT: PASS - overlapping windows were rejected at boot"
    exit 0
fi
echo "RESULT: FAIL - the overlap was not detected"
exit 1
