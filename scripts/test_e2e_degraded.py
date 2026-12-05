#!/usr/bin/env python3
"""End-to-end test: partial device failure over real Modbus TCP + HTTP.

Unlike test_dashboard_health.py (which feeds readings straight into the state
object), this starts a real Modbus TCP server that maps *only* Pump-1, points
the real dashboard at it, and checks what the real HTTP API reports.

The regression: with Valve-1 unreachable, /api/health used to return 200 and
/api/data claimed "connected": true with no way to see the failure.

    python3 scripts/test_e2e_degraded.py
"""

import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import warnings
from pathlib import Path

# pymodbus 3.16 deprecates the datastore classes this test uses in favour of
# SimData/SimDevice. They still work and keep the test small; silence the noise
# so a real failure is not buried in warnings.
warnings.filterwarnings("ignore", category=DeprecationWarning)

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

MODBUS_PORT = 15120
HTTP_PORT = 18123

failures = []


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print("[{}] {}{}".format(status, label,
                             " -> {}".format(detail) if detail else ""))
    if not condition:
        failures.append(label)


def start_modbus_server(ready: threading.Event, errors: list):
    """Serve registers 0..2 and 5 only: Valve-1 (base 10) is unmapped."""
    import asyncio

    from pymodbus.datastore import (
        ModbusDeviceContext,
        ModbusSequentialDataBlock,
        ModbusServerContext,
        ModbusSparseDataBlock,
    )
    from pymodbus.server import StartAsyncTcpServer

    def run():
        async def serve():
            # Sparse: only Pump-1's window exists, so a read of base 10 is an
            # illegal-address exception -- a real per-device failure.
            block = ModbusSparseDataBlock({0: 1000, 1: 380, 2: 1, 5: 0})
            context = ModbusServerContext(
                devices=ModbusDeviceContext(hr=block), single=True
            )
            await StartAsyncTcpServer(
                context=context, address=("127.0.0.1", MODBUS_PORT)
            )

        try:
            ready.set()
            asyncio.run(serve())
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def get(path):
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:{}{}".format(HTTP_PORT, path), timeout=10
        ) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as exc:
        return exc.code, json.load(exc)


def main():
    ready = threading.Event()
    errors = []
    start_modbus_server(ready, errors)
    ready.wait(10)

    # Give the TCP listener a moment to bind.
    time.sleep(1.0)
    if errors:
        print("FAIL: modbus server did not start:", errors[0])
        return 2

    config = ROOT / "e2e_degraded_config.json"
    config.write_text(json.dumps({
        "_comment": "e2e test: Valve-1 base 10 is unmapped on the test server.",
        "devices": [
            {"id": 0, "name": "Pump-1", "type": "pump", "reg_base": 0},
            {"id": 1, "name": "Valve-1", "type": "valve", "reg_base": 10},
        ],
    }), encoding="utf-8")

    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "host" / "dashboard.py"),
         "--port", str(HTTP_PORT),
         "--modbus-port", str(MODBUS_PORT),
         "--config", str(config)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )

    try:
        deadline = time.time() + 40
        payload = None
        while time.time() < deadline:
            if proc.poll() is not None:
                print("FAIL: dashboard exited early")
                print(proc.stdout.read())
                return 2
            try:
                _, payload = get("/api/data")
                if payload.get("polls", 0) >= 2:
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1)

        if payload is None or payload.get("polls", 0) < 2:
            print("FAIL: dashboard never completed a poll round")
            return 2

        # --- the real partial-failure verdict -----------------------------
        check("e2e: one device answered, one failed",
              payload["devices_ok"] == 1 and payload["devices_failed"] == 1,
              "ok={} failed={}".format(payload["devices_ok"],
                                       payload["devices_failed"]))
        check("e2e: status is 'degraded', not 'ok'",
              payload["status"] == "degraded", payload["status"])
        check("e2e: healthy device has real values",
              payload["devices"][0]["error"] is None
              and payload["devices"][0]["target"] == 1000,
              payload["devices"][0])
        check("e2e: failed device carries an error",
              bool(payload["devices"][1]["error"]),
              payload["devices"][1]["error"])
        check("e2e: failures names Valve-1",
              [f["name"] for f in payload["failures"]] == ["Valve-1"],
              payload["failures"])

        status, health = get("/api/health")
        check("e2e: /api/health returns 503 (was 200 before the fix)",
              status == 503, status)
        check("e2e: /api/health status 'degraded'",
              health["status"] == "degraded", health.get("status"))
        check("e2e: /api/health still reports the link as connected",
              health["modbus_connected"] is True, health)
        check("e2e: /api/health counts the failure",
              health["devices_failed"] == 1 and health["devices_ok"] == 1,
              health)

        # --- the UI template must render that verdict ---------------------
        with urllib.request.urlopen(
            "http://127.0.0.1:{}/".format(HTTP_PORT), timeout=10
        ) as response:
            page = response.read().decode("utf-8")
        check("e2e: served page includes the degraded branch",
              '"degraded"' in page and ".dot.degraded" in page)

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        config.unlink(missing_ok=True)

    print()
    if failures:
        print("RESULT: {} check(s) failed: {}".format(
            len(failures), ", ".join(failures)))
        return 1
    print("RESULT: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
