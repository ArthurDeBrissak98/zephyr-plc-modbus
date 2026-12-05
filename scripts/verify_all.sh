#!/usr/bin/env bash
# Final full verification run for the architecture review work.
#
# Runs every check that guards the reviewed findings, in dependency order, and
# prints one summary line per stage. Each stage is independent: a failure is
# recorded and the run continues, so a single problem does not hide the rest.
set -u

REPO=/mnt/c/Users/arthu/Desktop/zephyr-plc-modbus
cd "$REPO" || exit 1
PY="$HOME/zephyrproject/.venv/bin/python3"

declare -a NAMES=()
declare -a RESULTS=()

stage() {
    local name="$1"; shift
    echo
    echo "################ $name ################"
    if "$@"; then
        echo "---- $name: PASS"
        NAMES+=("$name"); RESULTS+=("PASS")
    else
        echo "---- $name: FAIL"
        NAMES+=("$name"); RESULTS+=("FAIL")
    fi
}

# --- host-side checks that need no simulator -------------------------------
stage "register map consistency" \
    "$PY" scripts/check_register_map.py
stage "register map drift self-test" \
    bash scripts/check_register_map_selftest.sh
stage "local vendored assets" \
    bash scripts/check_local_assets.sh
stage "CI workflow validity" \
    "$PY" scripts/check_ci_workflow.py
stage "dashboard health states" \
    "$PY" scripts/test_dashboard_health.py
stage "dashboard timeouts" \
    "$PY" scripts/test_dashboard_timeouts.py
stage "dashboard auth/security" \
    "$PY" scripts/dashboard_auth_test.py
stage "dashboard e2e partial failure" \
    "$PY" scripts/test_e2e_degraded.py

# --- firmware checks (each starts/stops its own simulator) ----------------
stage "firmware smoke test + P0 regressions" \
    bash scripts/verify_p0.sh
stage "device window validation" \
    bash scripts/check_device_validation.sh

echo
echo "================ SUMMARY ================"
FAILED=0
for i in "${!NAMES[@]}"; do
    printf '  %-4s %s\n' "${RESULTS[$i]}" "${NAMES[$i]}"
    [ "${RESULTS[$i]}" = "PASS" ] || FAILED=1
done
echo "========================================="
if [ $FAILED -eq 0 ]; then
    echo "ALL STAGES PASSED"
else
    echo "SOME STAGES FAILED"
fi
exit $FAILED
