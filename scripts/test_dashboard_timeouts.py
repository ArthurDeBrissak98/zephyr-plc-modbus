#!/usr/bin/env python3
"""Regression test for dashboard timeout / lock behaviour (no simulator needed).

Guards against the failure mode where a stalled Modbus device makes the HMI
unresponsive:

  * pymodbus defaults to timeout=3 with retries=3, so one unresponsive
    transaction costs up to ~12s of held link lock;
  * the poller holds that lock across the network I/O;
  * every /api/command handler therefore waits behind it.

The test stands up a TCP listener that accepts connections but never answers
-- a hung device -- and asserts that reads and writes stay bounded, and that a
command arriving while the link is busy fails fast instead of blocking for a
whole transaction.

Run:

    python scripts/test_dashboard_timeouts.py

Exit code 0 means every check passed.
"""

import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "host"))

try:
    import dashboard
except ImportError as exc:  # pragma: no cover
    print("FAIL: cannot import the dashboard module: {}".format(exc))
    sys.exit(2)

# Generous ceilings: they only need to be far below the ~12s default, while
# tolerating a slow or loaded CI machine.
READ_CEILING = 4.0
BUSY_CEILING = 4.0

failures = []


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print("[{}] {}{}".format(status, label, " -> {}".format(detail) if detail else ""))
    if not condition:
        failures.append(label)


class SilentServer:
    """Accepts TCP connections and never replies: a hung Modbus device."""

    def __init__(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.port = self._sock.getsockname()[1]
        self._held = []
        self._thread = threading.Thread(target=self._accept_forever, daemon=True)
        self._thread.start()

    def _accept_forever(self):
        while True:
            try:
                client, _ = self._sock.accept()
            except OSError:
                return
            self._held.append(client)

    def close(self):
        self._sock.close()
        for client in self._held:
            try:
                client.close()
            except OSError:
                pass


def timed(fn):
    """Run fn(), returning (seconds, exception or None)."""
    started = time.monotonic()
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - the failure itself is the point
        return time.monotonic() - started, exc
    return time.monotonic() - started, None


def main():
    device = dashboard.Device(0, "Pump-1", "pump", 0)

    # --- the shipped defaults must actually be tuned -----------------------
    check("default MODBUS_TIMEOUT is short (<= 1s)",
          dashboard.MODBUS_TIMEOUT <= 1.0, dashboard.MODBUS_TIMEOUT)
    check("default MODBUS_RETRIES disables the retry storm",
          dashboard.MODBUS_RETRIES == 0, dashboard.MODBUS_RETRIES)

    server = SilentServer()
    try:
        link = dashboard.ModbusLink(
            "127.0.0.1", server.port, 1,
            timeout=dashboard.MODBUS_TIMEOUT,
            retries=dashboard.MODBUS_RETRIES,
            lock_timeout=dashboard.COMMAND_TIMEOUT,
        )

        # --- a read against a hung device stays bounded -------------------
        elapsed, exc = timed(lambda: link.read_device(device))
        check("read against a hung device fails fast",
              exc is not None and elapsed < READ_CEILING,
              "{:.2f}s, {}".format(elapsed, type(exc).__name__ if exc else "no error"))

        # --- and it does not leave the lock held --------------------------
        check("link lock is released after a failed read",
              not link._lock.locked())

        # --- a write against a hung device stays bounded ------------------
        elapsed, exc = timed(lambda: link.write_command(device, dashboard.CMD_START))
        check("write against a hung device fails fast",
              exc is not None and elapsed < READ_CEILING,
              "{:.2f}s, {}".format(elapsed, type(exc).__name__ if exc else "no error"))

        # --- a command must not queue up behind a stalled transaction -----
        # Simulate the poller being stuck mid-transaction by holding the lock,
        # then assert the HTTP path gives up instead of waiting it out.
        link._lock.acquire()
        try:
            elapsed, exc = timed(lambda: link.write_command(device, dashboard.CMD_START))
        finally:
            link._lock.release()

        check("command against a busy link raises ModbusLinkBusy",
              isinstance(exc, dashboard.ModbusLinkBusy),
              type(exc).__name__ if exc else "no error")
        check("busy link is abandoned at COMMAND_TIMEOUT",
              exc is not None and elapsed < BUSY_CEILING,
              "{:.2f}s (limit {:.2f}s)".format(elapsed, dashboard.COMMAND_TIMEOUT))

        link.close()
    finally:
        server.close()

    print()
    if failures:
        print("RESULT: {} check(s) failed: {}".format(len(failures), ", ".join(failures)))
        return 1

    print("RESULT: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
