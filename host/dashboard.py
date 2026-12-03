#!/usr/bin/env python3
"""Flask HMI dashboard for the Zephyr PLC Modbus TCP server.

Polls the simulator over Modbus TCP in a background thread, keeps a rolling
history, and exposes it to a small dark-themed web UI.

Run (simulator must already be running):

    python host/dashboard.py

Then open http://127.0.0.1:8000

Every option below is available both as a command-line flag (see
`python host/dashboard.py --help`) and as an environment variable:

    MODBUS_HOST       Modbus server host        (default 127.0.0.1)
    MODBUS_PORT       Modbus server port        (default 1502)
    MODBUS_UNIT_ID    Modbus unit/slave id      (default 1)
    DASHBOARD_HOST    HTTP bind address         (default 127.0.0.1)
    DASHBOARD_PORT    HTTP port                 (default 8000)
    POLL_INTERVAL     Modbus poll period, sec   (default 0.5)
    UI_REFRESH        Browser refresh, sec      (default 1.0)
    HISTORY_SIZE      Samples kept for the plot (default 100)
"""

from __future__ import annotations

import argparse
import atexit
import inspect
import logging
import os
import threading
import time
from collections import deque

from flask import Flask, jsonify, render_template, request

try:
    from pymodbus.client import ModbusTcpClient
except ImportError:  # pragma: no cover
    raise SystemExit(
        "pymodbus is not installed.\n"
        "Install the dashboard dependencies with:\n"
        "    python -m pip install -r host/requirements.txt"
    )

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

MODBUS_HOST = os.environ.get("MODBUS_HOST", "127.0.0.1")
MODBUS_PORT = int(os.environ.get("MODBUS_PORT", "1502"))
MODBUS_UNIT_ID = int(os.environ.get("MODBUS_UNIT_ID", "1"))

DASHBOARD_HOST = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
DASHBOARD_PORT = int(os.environ.get("DASHBOARD_PORT", "8000"))

POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "0.5"))
UI_REFRESH = float(os.environ.get("UI_REFRESH", "1.0"))
HISTORY_SIZE = int(os.environ.get("HISTORY_SIZE", "100"))

# Holding-register map, mirrors app/src/modbus_server.c
REG_TARGET_RPM = 0
REG_CURRENT_RPM = 1
REG_STATE = 2
REG_COMMAND = 5

CMD_START = 1
CMD_STOP = 2
CMD_RESET = 3
VALID_COMMANDS = (CMD_START, CMD_STOP, CMD_RESET)

STATE_NAMES = {0: "IDLE", 1: "RUN", 2: "FAULT"}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("dashboard")


# --------------------------------------------------------------------------
# Modbus access
# --------------------------------------------------------------------------

class ModbusLink:
    """Thread-safe wrapper around the pymodbus TCP client.

    Two things shape this class:

    * pymodbus clients are not safe to use from several threads at once, and
      both the polling thread and the HTTP request handlers talk to the
      server, so every transaction is serialized with a lock.

    * The Zephyr server accepts and serves one TCP connection at a time
      (its accept loop handles a client until it disconnects). Holding a
      persistent connection would therefore lock out every other Modbus
      client -- `scripts/smoke_test.py`, for instance. To stay a good
      citizen, the connection is opened per transaction and closed again,
      so the server is free between polls.
    """

    def __init__(self, host: str, port: int, unit_id: int) -> None:
        self._host = host
        self._port = port
        self._unit_id = unit_id
        self._lock = threading.Lock()
        self._client = ModbusTcpClient(host, port=port)
        self._device_kwarg = self._detect_device_kwarg()

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._port

    def _detect_device_kwarg(self) -> str | None:
        """pymodbus renamed the unit-id argument over time; detect it once."""
        try:
            params = inspect.signature(
                self._client.read_holding_registers
            ).parameters
        except (TypeError, ValueError):  # pragma: no cover
            return None
        for name in ("device_id", "slave", "unit"):
            if name in params:
                return name
        return None

    def _unit_kwargs(self) -> dict:
        return {self._device_kwarg: self._unit_id} if self._device_kwarg else {}

    def _connect(self) -> None:
        """Open a fresh connection. Caller must hold the lock."""
        try:
            self._client.close()
        except Exception:  # noqa: BLE001 - close() must never mask the retry
            pass

        if not self._client.connect():
            raise ConnectionError(
                f"cannot reach Modbus server at {self._host}:{self._port}"
            )

    def _disconnect(self) -> None:
        """Release the connection. Caller must hold the lock."""
        try:
            self._client.close()
        except Exception:  # noqa: BLE001
            pass

    def read_status(self) -> dict:
        """Read target RPM, current RPM and state in one transaction."""
        with self._lock:
            self._connect()
            try:
                # One request for registers 0..2 keeps the values consistent.
                response = self._client.read_holding_registers(
                    REG_TARGET_RPM, count=3, **self._unit_kwargs()
                )
                if response.isError():
                    raise ConnectionError(f"Modbus read error: {response}")

                target, current, state = response.registers[:3]
                return {
                    "target_rpm": int(target),
                    "current_rpm": int(current),
                    "state": int(state),
                }
            finally:
                self._disconnect()

    def write_command(self, command: int) -> None:
        """Write a command code to the command register."""
        with self._lock:
            self._connect()
            try:
                response = self._client.write_register(
                    REG_COMMAND, command, **self._unit_kwargs()
                )
                if response.isError():
                    raise ConnectionError(f"Modbus write error: {response}")
            finally:
                self._disconnect()

    def close(self) -> None:
        with self._lock:
            self._disconnect()


# --------------------------------------------------------------------------
# Shared state
# --------------------------------------------------------------------------

class DashboardState:
    """Latest reading plus a bounded history, safe for concurrent access."""

    def __init__(self, history_size: int) -> None:
        self._lock = threading.Lock()
        self._history: deque[dict] = deque(maxlen=history_size)
        self._latest: dict | None = None
        self._connected = False
        self._error: str | None = None
        self._polls = 0

    def record(self, sample: dict) -> None:
        with self._lock:
            self._latest = sample
            self._history.append(sample)
            self._connected = True
            self._error = None
            self._polls += 1

    def record_failure(self, message: str) -> None:
        with self._lock:
            self._connected = False
            self._error = message

    def snapshot(self) -> dict:
        with self._lock:
            latest = self._latest
            history = list(self._history)
            return {
                "connected": self._connected,
                "error": self._error,
                "polls": self._polls,
                "latest": latest,
                "history": history,
            }


# --------------------------------------------------------------------------
# Polling thread
# --------------------------------------------------------------------------

def poll_forever(link: ModbusLink, state: DashboardState,
                 interval: float, stop: threading.Event) -> None:
    """Read the PLC state every `interval` seconds until `stop` is set."""
    log.info("Polling %s:%s every %.2fs", MODBUS_HOST, MODBUS_PORT, interval)

    while not stop.is_set():
        started = time.monotonic()
        try:
            reading = link.read_status()
            reading["timestamp"] = time.time()
            reading["state_name"] = STATE_NAMES.get(reading["state"], "UNKNOWN")
            state.record(reading)
        except Exception as exc:  # noqa: BLE001 - keep polling after any error
            state.record_failure(str(exc))
            log.debug("Poll failed: %s", exc)

        # Subtract the time the request took so the period stays close to
        # `interval` instead of drifting.
        elapsed = time.monotonic() - started
        stop.wait(max(0.0, interval - elapsed))


# --------------------------------------------------------------------------
# Flask application
# --------------------------------------------------------------------------

app = Flask(__name__)

link = ModbusLink(MODBUS_HOST, MODBUS_PORT, MODBUS_UNIT_ID)
state = DashboardState(HISTORY_SIZE)
_stop = threading.Event()

# Overridden by main() from the command-line options.
app.config.setdefault("UI_REFRESH", UI_REFRESH)
app.config.setdefault("HISTORY_SIZE", HISTORY_SIZE)


@app.route("/")
def index():
    return render_template(
        "index.html",
        modbus_host=link.host,
        modbus_port=link.port,
        ui_refresh=app.config["UI_REFRESH"],
        history_size=app.config["HISTORY_SIZE"],
    )


@app.route("/api/data")
def api_data():
    payload = state.snapshot()
    payload["modbus"] = {"host": link.host, "port": link.port}
    return jsonify(payload)


@app.route("/api/command", methods=["POST"])
def api_command():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "expected a JSON object"}), 400

    raw = body.get("command")
    if isinstance(raw, bool) or not isinstance(raw, int):
        return jsonify(
            {"ok": False, "error": "'command' must be an integer 1, 2 or 3"}
        ), 400

    if raw not in VALID_COMMANDS:
        return jsonify(
            {"ok": False, "error": f"unsupported command {raw}; use 1, 2 or 3"}
        ), 400

    try:
        link.write_command(raw)
    except Exception as exc:  # noqa: BLE001
        log.warning("Command %s failed: %s", raw, exc)
        return jsonify({"ok": False, "error": str(exc)}), 502

    log.info("Command %s accepted", raw)
    return jsonify({"ok": True, "command": raw})


@app.route("/api/health")
def api_health():
    snapshot = state.snapshot()
    return jsonify({
        "status": "ok",
        "modbus_connected": snapshot["connected"],
        "polls": snapshot["polls"],
    }), (200 if snapshot["connected"] else 503)


def _shutdown() -> None:
    _stop.set()
    link.close()


atexit.register(_shutdown)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Flask HMI dashboard for the Zephyr PLC Modbus TCP server.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--modbus-host", default=MODBUS_HOST,
                        help="Modbus server host")
    parser.add_argument("--modbus-port", type=int, default=MODBUS_PORT,
                        help="Modbus server port")
    parser.add_argument("--unit-id", type=int, default=MODBUS_UNIT_ID,
                        help="Modbus unit (slave) id")
    parser.add_argument("--host", default=DASHBOARD_HOST,
                        help="HTTP bind address")
    parser.add_argument("--port", type=int, default=DASHBOARD_PORT,
                        help="HTTP port")
    parser.add_argument("--poll-interval", type=float, default=POLL_INTERVAL,
                        help="Modbus poll period, seconds")
    parser.add_argument("--ui-refresh", type=float, default=UI_REFRESH,
                        help="Browser refresh period, seconds")
    parser.add_argument("--history-size", type=int, default=HISTORY_SIZE,
                        help="Number of samples kept for the chart")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)

    # Route handlers and the poller read these module-level objects, so
    # rebuild them here where the command-line options are known.
    global link, state
    link = ModbusLink(args.modbus_host, args.modbus_port, args.unit_id)
    state = DashboardState(args.history_size)
    app.config["UI_REFRESH"] = args.ui_refresh
    app.config["HISTORY_SIZE"] = args.history_size

    poller = threading.Thread(
        target=poll_forever,
        args=(link, state, args.poll_interval, _stop),
        name="modbus-poller",
        daemon=True,
    )
    poller.start()

    log.info("Dashboard on http://%s:%d", args.host, args.port)
    log.info("Reading Modbus server at %s:%d",
             args.modbus_host, args.modbus_port)

    try:
        # use_reloader=False: the reloader would spawn a second process and
        # therefore a second polling thread.
        app.run(
            host=args.host,
            port=args.port,
            debug=False,
            threaded=True,
            use_reloader=False,
        )
    except KeyboardInterrupt:
        pass
    finally:
        _shutdown()


if __name__ == "__main__":
    main()
