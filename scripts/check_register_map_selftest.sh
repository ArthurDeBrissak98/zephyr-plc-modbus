#!/usr/bin/env bash
# Prove check_register_map.py actually detects drift.
#
# A consistency check that passes on a consistent tree proves nothing. This
# mutates each copy of the register map in turn and requires the check to fail.
# Every mutation is reverted immediately.
set -u

REPO=/mnt/c/Users/arthu/Desktop/zephyr-plc-modbus
cd "$REPO" || exit 1
PY="$HOME/zephyrproject/.venv/bin/python3"
FAILED=0

mutate_and_expect_failure() {
    local label="$1" file="$2" from="$3" to="$4"
    local backup
    backup=$(mktemp)
    cp "$file" "$backup"

    "$PY" - "$file" "$from" "$to" <<'PYEOF'
import sys
path, old, new = sys.argv[1], sys.argv[2], sys.argv[3]
src = open(path, encoding="utf-8").read()
if old not in src:
    print(f"  !! pattern not found in {path}: {old!r}")
    sys.exit(2)
open(path, "w", encoding="utf-8").write(src.replace(old, new, 1))
PYEOF
    local patched=$?
    if [ $patched -ne 0 ]; then
        cp "$backup" "$file"; rm -f "$backup"
        echo "  SKIP $label (could not patch)"
        FAILED=1
        return
    fi

    local out rc
    out=$("$PY" scripts/check_register_map.py 2>&1)
    rc=$?
    cp "$backup" "$file"; rm -f "$backup"

    if [ $rc -ne 0 ]; then
        echo "  PASS  $label -> detected"
        echo "$out" | sed -n '3,4p' | sed 's/^/          /'
    else
        echo "  FAIL  $label -> NOT detected (check returned 0)"
        FAILED=1
    fi
}

echo "=== baseline: consistent tree must pass ==="
"$PY" scripts/check_register_map.py || { echo "baseline FAILED"; exit 1; }

echo
echo "=== drift detection ==="
mutate_and_expect_failure \
    "dashboard.py command offset 5 -> 6" \
    host/dashboard.py "REG_COMMAND = 5" "REG_COMMAND = 6"

mutate_and_expect_failure \
    "smoke_test.py state offset 2 -> 3" \
    scripts/smoke_test.py "REG_STATE = 2" "REG_STATE = 3"

mutate_and_expect_failure \
    "host/config.json reg_base 10 -> 11" \
    host/config.json '"reg_base": 10' '"reg_base": 11'

mutate_and_expect_failure \
    "devices.c reg_base 10 -> 11" \
    app/src/devices.c ".reg_base = 10," ".reg_base = 11,"

mutate_and_expect_failure \
    "README register table base 10 -> 12" \
    README.md "| Valve-1 | 10 | 10 | 11 | 12 | 15 |" "| Valve-1 | 12 | 10 | 11 | 12 | 15 |"

echo
echo "=== overlap detection (config with colliding windows) ==="
backup=$(mktemp)
cp host/config.json "$backup"
"$PY" - <<'PYEOF'
import json
cfg = json.load(open("host/config.json", encoding="utf-8"))
cfg["devices"][1]["reg_base"] = 3      # collides with Pump-1 window 0..5
json.dump(cfg, open("host/config.json", "w", encoding="utf-8"), indent=2)
PYEOF
if "$PY" scripts/check_register_map.py > /tmp/overlap_check.log 2>&1; then
    echo "  FAIL  overlapping config was accepted"
    FAILED=1
else
    echo "  PASS  overlapping config rejected"
    grep -a "overlapping" /tmp/overlap_check.log | sed 's/^/          /'
fi
cp "$backup" host/config.json; rm -f "$backup"

echo
echo "=== final: tree must be consistent again ==="
"$PY" scripts/check_register_map.py || { echo "tree left inconsistent"; exit 1; }

echo
if [ $FAILED -eq 0 ]; then
    echo "ALL DRIFT CHECKS PASSED"
else
    echo "SOME DRIFT CHECKS FAILED"
fi
exit $FAILED
