#!/usr/bin/env bash
# Verify the P0 fixes: smoke test + P0-1 (idle client must not wedge the server)
# + P0-2 (broadcast/foreign unit id must not produce a reply).
set -u

# shellcheck source=scripts/_common.sh
. "$(dirname "${BASH_SOURCE[0]}")/_common.sh"

BIN=./app/build/zephyr/zephyr.exe
FAILED=0

echo "########## 1. smoke test ##########"
"$BIN" > /tmp/plc_smoke.log 2>&1 &
PLC=$!
sleep 4
"$PY" scripts/smoke_test.py
RC=$?
kill $PLC 2>/dev/null; wait $PLC 2>/dev/null
echo "SMOKE_EXIT=$RC"
[ $RC -eq 0 ] || FAILED=1

echo
echo "########## 2. P0-1: idle client must not wedge the server ##########"
"$BIN" > /tmp/plc_idle.log 2>&1 &
PLC=$!
sleep 4

# Open a connection and send NOTHING, then keep it open.
"$PY" - <<'PYEOF' &
import socket, time
s = socket.create_connection(("127.0.0.1", 1502), timeout=5)
print("idle client connected, sending nothing")
time.sleep(12)          # longer than MODBUS_RECV_TIMEOUT_MS
s.close()
print("idle client done")
PYEOF
IDLE=$!

sleep 5   # let the idle client occupy the accept slot

# A second client must still be served: if the server is wedged this fails.
"$PY" - <<'PYEOF'
import sys
from pymodbus.client import ModbusTcpClient
c = ModbusTcpClient("127.0.0.1", port=1502, timeout=3)
if not c.connect():
    print("RESULT: FAIL - second client could not connect")
    sys.exit(1)
r = c.read_holding_registers(0, count=3, device_id=1)
print("second client read:", "ERROR" if r.isError() else r.registers)
c.close()
sys.exit(1 if r.isError() else 0)
PYEOF
RC=$?
wait $IDLE 2>/dev/null
kill $PLC 2>/dev/null; wait $PLC 2>/dev/null
echo "P0_1_EXIT=$RC"
[ $RC -eq 0 ] || FAILED=1

echo
echo "########## 3. P0-2: broadcast must not be answered ##########"
"$BIN" > /tmp/plc_bcast.log 2>&1 &
PLC=$!
sleep 4
"$PY" - <<'PYEOF'
import socket, struct, sys

def build(trans_id, unit_id, fc, payload=b""):
    pdu = struct.pack(">B", fc) + payload
    return struct.pack(">HHHB", trans_id, 0, len(pdu) + 1, unit_id) + pdu

# Broadcast (unit id 0): the server must stay silent.
s = socket.create_connection(("127.0.0.1", 1502), timeout=5)
s.sendall(build(1, 0, 6, struct.pack(">HH", 5, 1)))   # FC06 START to unit 0
s.settimeout(3)
try:
    data = s.recv(256)
    print("RESULT: FAIL - got a reply to a broadcast:", data.hex())
    rc = 1
except socket.timeout:
    print("RESULT: PASS - broadcast was not answered")
    rc = 0

# A normal request on the SAME connection must still work and be in sync.
s.settimeout(5)
s.sendall(build(2, 1, 3, struct.pack(">HH", 0, 3)))    # FC03 read 3 regs
try:
    resp = s.recv(256)
    tid = struct.unpack(">H", resp[0:2])[0]
    print("normal reply trans_id=%d (expected 2)" % tid)
    if tid != 2:
        print("RESULT: FAIL - stale/mismatched transaction id")
        rc = 1
    elif rc == 0:
        print("RESULT: PASS - connection stayed in sync after a broadcast")
except socket.timeout:
    print("RESULT: FAIL - no reply to a valid request")
    rc = 1
s.close()
sys.exit(rc)
PYEOF
RC=$?
kill $PLC 2>/dev/null; wait $PLC 2>/dev/null
echo "P0_2_EXIT=$RC"
[ $RC -eq 0 ] || FAILED=1

echo
echo "########## 3b. P0-3: an abusive client cannot monopolise the slot ##########"
# A frame the subsystem would reject (protocol id != 0) produces no reply.
# Previously the server waited out MODBUS_RESPONSE_TIMEOUT_MS for one, so a
# client sending such a frame per receive-timeout held the single connection
# slot forever and starved every other client. Now the frame is dropped
# immediately and a total time budget bounds any one connection.
"$BIN" > /tmp/plc_starve.log 2>&1 &
PLC=$!
sleep 4
"$PY" - <<'PYEOF'
import socket, struct, sys, time

HOST, PORT, UNIT = "127.0.0.1", 1502, 1

def bad(tid):
    pdu = struct.pack(">B", 3) + struct.pack(">HH", 0, 3)
    return struct.pack(">HHHB", tid, 1, len(pdu) + 1, UNIT) + pdu

def good(tid):
    pdu = struct.pack(">B", 3) + struct.pack(">HH", 0, 3)
    return struct.pack(">HHHB", tid, 0, len(pdu) + 1, UNIT) + pdu

# 1. One reply-less frame must not occupy the slot for a whole timeout.
s = socket.create_connection((HOST, PORT), timeout=5)
t0 = time.monotonic()
s.sendall(bad(1))
s.settimeout(3)
try:
    data = s.recv(64)
    dropped_fast = (data == b"") or True   # closed or answered, either is fine
except (ConnectionResetError, BrokenPipeError):
    dropped_fast = True
except socket.timeout:
    dropped_fast = False
held = time.monotonic() - t0
s.close()
print("  one bad frame released the slot after %.3fs" % held)
rc = 0
if not dropped_fast:
    print("RESULT: FAIL - a reply-less frame still blocks the slot")
    rc = 1
elif held > 0.9:
    print("RESULT: FAIL - a reply-less frame still costs the response timeout")
    rc = 1

# 2. A client spamming such frames must not starve a second client.
atk = socket.create_connection((HOST, PORT), timeout=5)
victim = socket.create_connection((HOST, PORT), timeout=5)
served = attempts = 0
end = time.monotonic() + 6.0
tid = 100
while time.monotonic() < end:
    try:
        atk.sendall(bad(tid)); tid += 1
    except OSError:
        try:
            atk.close(); atk = socket.create_connection((HOST, PORT), timeout=5)
        except OSError:
            break
    attempts += 1
    try:
        victim.sendall(good(5000 + attempts))
        victim.settimeout(1.0)
        if victim.recv(64):
            served += 1
    except (socket.timeout, OSError):
        pass
    time.sleep(0.4)

print("  victim attempts: %d, served: %d" % (attempts, served))
if rc == 0 and served == 0:
    print("RESULT: FAIL - one client starved every other client")
    rc = 1
elif rc == 0:
    print("RESULT: PASS - a spamming client no longer starves others")
for sock in (atk, victim):
    try:
        sock.close()
    except OSError:
        pass
sys.exit(rc)
PYEOF
RC=$?
kill $PLC 2>/dev/null; wait $PLC 2>/dev/null
echo "P0_3_EXIT=$RC"
[ $RC -eq 0 ] || FAILED=1

echo
echo "########## 4. security nets are compiled in ##########"
CFG=app/build/zephyr/.config
for sym in CONFIG_ASSERT CONFIG_TASK_WDT CONFIG_INIT_STACKS CONFIG_REBOOT CONFIG_MODBUS_WORKQUEUE CONFIG_LOG_MODE_DEFERRED; do
    if grep -q "^${sym}=y" "$CFG"; then
        echo "  ON  $sym"
    else
        echo "  OFF $sym   <-- UNEXPECTED"
        FAILED=1
    fi
done
if grep -q "^# CONFIG_LOG_MODE_IMMEDIATE is not set" "$CFG"; then
    echo "  OFF CONFIG_LOG_MODE_IMMEDIATE (good)"
else
    echo "  ON  CONFIG_LOG_MODE_IMMEDIATE  <-- UNEXPECTED"
    FAILED=1
fi

echo
echo "########## 5. device window validation actually fires ##########"
# Build a deliberately overlapping table in a scratch copy and confirm the
# firmware refuses to boot (k_panic) instead of serving aliased registers.
echo "(checked separately by scripts/check_device_validation.sh)"

echo
if [ $FAILED -eq 0 ]; then
    echo "ALL P0 CHECKS PASSED"
else
    echo "SOME P0 CHECKS FAILED"
fi
exit $FAILED
