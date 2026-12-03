#!/usr/bin/env python3
"""Flask HMI dashboard for the Zephyr PLC Modbus TCP server.

Polls every device listed in ``host/config.json`` over Modbus TCP in a
background thread, keeps a rolling history per device, and serves a
dark-themed web UI that builds its cards dynamically from that config.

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
    CONFIG_PATH       Device list JSON          (default host/config.json)
    POLL_INTERVAL     Modbus poll period, sec   (default 0.5)
    UI_REFRESH        Browser refresh, sec      (default 1.0)
    HISTORY_SIZE      Samples kept for the plot (default 100)
"""

from __future__ import annotations

import argparse
import atexit
import inspect
import json
import logging
import os
import threading
import time
from collections import deque
from pathlib import Path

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

HERE = Path(__file__).resolve().parent

MODBUS_HOST = os.environ.get("MODBUS_HOST", "127.0.0.1")
MODBUS_PORT = int(os.environ.get("MODBUS_PORT", "1502"))
MODBUS_UNIT_ID = int(os.environ.get("MODBUS_UNIT_ID", "1"))

DASHBOARD_HOST = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
DASHBOARD_PORT = int(os.environ.get("DASHBOARD_PORT", "8000"))

CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", HERE / "config.json"))

POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "0.5"))
UI_REFRESH = float(os.environ.get("UI_REFRESH", "1.0"))
HISTORY_SIZE = int(os.environ.get("HISTORY_SIZE", "100"))

# Per-device register layout, relative to the device's reg_base.
# Mirrors app/include/devices.h.
REG_TARGET = 0
REG_CURRENT = 1
REG_STATE = 2
REG_COMMAND = 5
STATUS_COUNT = 3

CMD_START = 1
CMD_STOP = 2
CMD_RESET = 3
VALID_COMMANDS = (CMD_START, CMD_STOP, CMD_RESET)
COMMAND_NAMES = {CMD_START: "START", CMD_STOP: "STOP", CMD_RESET: "RESET"}

STATE_NAMES = {0: "IDLE", 1: "RUN", 2: "FAULT"}

# Engineering unit per device type, used for display only.
UNIT_BY_TYPE = {"pump": "rpm", "valve": "%"}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("dashboard")


# --------------------------------------------------------------------------
# Device configuration
# --------------------------------------------------------------------------

class Device:
    """One entry from config.json."""

    def __init__(self, device_id: int, name: str, type_: str,
                 reg_base: int) -> None:
        self.id = device_id
        self.name = name
        self.type = type_
        self.reg_base = reg_base

    @property
    def unit(self) -> str:
        return UNIT_BY_TYPE.get(self.type, "")

    @property
    def command_reg(self) -> int:
        return self.reg_base + REG_COMMAND

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "reg_base": self.reg_base,
            "unit": self.unit,
        }

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Device {self.id} {self.name} base={self.reg_base}>"


def load_devices(path: Path) -> list[Device]:
    """Read and validate the device list.

    Raises SystemExit with an actionable message: a bad config should fail
    loudly at startup rather than produce confusing Modbus errors later.
    """
    if not path.exists():
        raise SystemExit(
            f"device config not found: {path}\n"
            "Create it, or point CONFIG_PATH / --config at an existing file."
        )

    try:
        # utf-8-sig transparently strips a BOM, which editors on Windows
        # (Notepad, PowerShell) like to add. Plain utf-8 would choke on it.
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{path} is not valid JSON: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise SystemExit(
            f"{path} is not valid UTF-8 text: {exc}\n"
            "Save the file as UTF-8 (without a UTF-16 encoding)."
        ) from exc

    if not isinstance(raw, dict) or not isinstance(raw.get("devices"), list):
        raise SystemExit(f'{path} must contain a "devices" array')

    devices: list[Device] = []
    seen_ids: set[int] = set()
    seen_bases: set[int] = set()

    for index, entry in enumerate(raw["devices"]):
        where = f"{path}: devices[{index}]"
        if not isinstance(entry, dict):
            raise SystemExit(f"{where} must be an object")

        for field in ("id", "name", "type", "reg_base"):
            if field not in entry:
                raise SystemExit(f'{where} is missing "{field}"')

        device_id = entry["id"]
        reg_base = entry["reg_base"]
        name = entry["name"]
        type_ = entry["type"]

        if isinstance(device_id, bool) or not isinstance(device_id, int):
            raise SystemExit(f'{where}: "id" must be an integer')
        if isinstance(reg_base, bool) or not isinstance(reg_base, int):
            raise SystemExit(f'{where}: "reg_base" must be an integer')
        if reg_base < 0:
            raise SystemExit(f'{where}: "reg_base" must not be negative')
        if not isinstance(name, str) or not name:
            raise SystemExit(f'{where}: "name" must be a non-empty string')
        if not isinstance(type_, str) or not type_:
            raise SystemExit(f'{where}: "type" must be a non-empty string')

        if device_id in seen_ids:
            raise SystemExit(f"{where}: duplicate id {device_id}")
        # Two devices sharing a register window would silently alias each
        # other, which is exactly the kind of bug that is hard to spot later.
        if reg_base in seen_bases:
            raise SystemExit(f"{where}: duplicate reg_base {reg_base}")

        seen_ids.add(device_id)
        seen_bases.add(reg_base)
        devices.append(Device(device_id, name, type_, reg_base))

    if not devices:
        raise SystemExit(f"{path}: no devices defined")

    return devices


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

    def read_device(self, device: Device) -> dict:
        """Read target, current and state of one device in one transaction."""
        with self._lock:
            self._connect()
            try:
                response = self._client.read_holding_registers(
                    device.reg_base, count=STATUS_COUNT, **self._unit_kwargs()
                )
                if response.isError():
                    raise ConnectionError(
                        f"{device.name}: Modbus read error: {response}"
                    )

                target, current, state = response.registers[:STATUS_COUNT]
                return {
                    "id": device.id,
                    "name": device.name,
                    "type": device.type,
                    "unit": device.unit,
                    "target": int(target),
                    "current": int(current),
                    "state": int(state),
                    "state_name": STATE_NAMES.get(int(state), "UNKNOWN"),
                    "error": None,
                }
            finally:
                self._disconnect()

    def read_devices(self, devices: list[Device]) -> list[dict]:
        """Read every device, tolerating a per-device failure.

        One unreachable device should not blank the whole dashboard, so a
        failed read is reported in that device's own entry.
        """
        results = []
        for device in devices:
            try:
                results.append(self.read_device(device))
            except Exception as exc:  # noqa: BLE001
                results.append({
                    "id": device.id,
                    "name": device.name,
                    "type": device.type,
                    "unit": device.unit,
                    "target": None,
                    "current": None,
                    "state": None,
                    "state_name": "UNKNOWN",
                    "error": str(exc),
                })
        return results

    def write_command(self, device: Device, command: int) -> None:
        """Write a command code to a device's command register."""
        with self._lock:
            self._connect()
            try:
                response = self._client.write_register(
                    device.command_reg, command, **self._unit_kwargs()
                )
                if response.isError():
                    raise ConnectionError(
                        f"{device.name}: Modbus write error: {response}"
                    )
            finally:
                self._disconnect()

    def close(self) -> None:
        with self._lock:
            self._disconnect()


# --------------------------------------------------------------------------
# Shared state
# --------------------------------------------------------------------------

class DashboardState:
    """Latest reading per device plus bounded per-device histories.

    Safe for concurrent access: the polling thread writes, HTTP handlers read.
    """

    def __init__(self, devices: list[Device], history_size: int) -> None:
        self._lock = threading.Lock()
        self._devices = devices
        self._history: dict[int, deque[dict]] = {
            device.id: deque(maxlen=history_size) for device in devices
        }
        self._latest: list[dict] = []
        self._connected = False
        self._error: str | None = None
        self._polls = 0

    def record(self, readings: list[dict]) -> None:
        """Store one poll round: every device is sampled at one timestamp."""
        timestamp = time.time()
        with self._lock:
            self._latest = readings
            for reading in readings:
                self._history[reading["id"]].append({
                    "timestamp": timestamp,
                    "target": reading["target"],
                    "current": reading["current"],
                    "state": reading["state"],
                })

            # The link counts as up when at least one device answered.
            self._connected = any(r["error"] is None for r in readings)
            self._error = next(
                (r["error"] for r in readings if r["error"]), None
            )
            self._polls += 1

    def record_failure(self, message: str) -> None:
        with self._lock:
            self._connected = False
            self._error = message

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "connected": self._connected,
                "error": self._error,
                "polls": self._polls,
                "devices": [dict(reading) for reading in self._latest],
                "history": {
                    str(device_id): list(samples)
                    for device_id, samples in self._history.items()
                },
            }


# --------------------------------------------------------------------------
# Polling thread
# --------------------------------------------------------------------------

def poll_forever(link: ModbusLink, state: DashboardState,
                 devices: list[Device], interval: float,
                 stop: threading.Event) -> None:
    """Read every configured device every `interval` seconds."""
    names = ", ".join(device.name for device in devices)
    log.info("Polling %s:%s every %.2fs (%s)",
             link.host, link.port, interval, names)

    while not stop.is_set():
        started = time.monotonic()
        try:
            state.record(link.read_devices(devices))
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

_devices: list[Device] = []
_devices_by_id: dict[int, Device] = {}
link = ModbusLink(MODBUS_HOST, MODBUS_PORT, MODBUS_UNIT_ID)
state = DashboardState([], HISTORY_SIZE)
_stop = threading.Event()

# Overridden by main() from the command-line options.
app.config.setdefault("UI_REFRESH", UI_REFRESH)
app.config.setdefault("HISTORY_SIZE", HISTORY_SIZE)


def _device_catalog() -> list[dict]:
    return [device.as_dict() for device in _devices]


@app.route("/")
def index():
    return render_template(
        "index.html",
        modbus_host=link.host,
        modbus_port=link.port,
        ui_refresh=app.config["UI_REFRESH"],
        history_size=app.config["HISTORY_SIZE"],
    )


@app.route("/api/devices")
def api_devices():
    """The configured device list, so the UI can build cards dynamically."""
    return jsonify({"devices": _device_catalog()})


@app.route("/api/data")
def api_data():
    payload = state.snapshot()
    payload["modbus"] = {"host": link.host, "port": link.port}
    payload["config"] = _device_catalog()
    return jsonify(payload)


@app.route("/api/command", methods=["POST"])
def api_command():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "expected a JSON object"}), 400

    raw_device = body.get("device_id")
    if isinstance(raw_device, bool) or not isinstance(raw_device, int):
        return jsonify(
            {"ok": False, "error": "'device_id' must be an integer"}
        ), 400

    device = _devices_by_id.get(raw_device)
    if device is None:
        return jsonify(
            {"ok": False, "error": f"unknown device_id {raw_device}"}
        ), 404

    raw_command = body.get("command")
    if isinstance(raw_command, bool) or not isinstance(raw_command, int):
        return jsonify(
            {"ok": False, "error": "'command' must be an integer 1, 2 or 3"}
        ), 400

    if raw_command not in VALID_COMMANDS:
        return jsonify(
            {"ok": False,
             "error": f"unsupported command {raw_command}; use 1, 2 or 3"}
        ), 400

    try:
        link.write_command(device, raw_command)
    except Exception as exc:  # noqa: BLE001
        log.warning("Command %s to %s failed: %s",
                    raw_command, device.name, exc)
        return jsonify({"ok": False, "error": str(exc)}), 502

    log.info("%s: command %s accepted",
             device.name, COMMAND_NAMES.get(raw_command, raw_command))
    return jsonify({
        "ok": True,
        "device_id": device.id,
        "device_name": device.name,
        "command": raw_command,
        "command_name": COMMAND_NAMES.get(raw_command, str(raw_command)),
    })


@app.route("/api/health")
def api_health():
    snapshot = state.snapshot()
    return jsonify({
        "status": "ok",
        "modbus_connected": snapshot["connected"],
        "polls": snapshot["polls"],
        "devices": len(_devices),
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
    parser.add_argument("--config", type=Path, default=CONFIG_PATH,
                        help="Path to the device list JSON")
    parser.add_argument("--poll-interval", type=float, default=POLL_INTERVAL,
                        help="Modbus poll period, seconds")
    parser.add_argument("--ui-refresh", type=float, default=UI_REFRESH,
                        help="Browser refresh period, seconds")
    parser.add_argument("--history-size", type=int, default=HISTORY_SIZE,
                        help="Number of samples kept per device")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)

    # Route handlers and the poller read these module-level objects, so
    # rebuild them here where the command-line options are known.
    global link, state, _devices, _devices_by_id

    _devices = load_devices(args.config)
    _devices_by_id = {device.id: device for device in _devices}

    link = ModbusLink(args.modbus_host, args.modbus_port, args.unit_id)
    state = DashboardState(_devices, args.history_size)
    app.config["UI_REFRESH"] = args.ui_refresh
    app.config["HISTORY_SIZE"] = args.history_size

    log.info("Loaded %d device(s) from %s", len(_devices), args.config)
    for device in _devices:
        log.info("  id=%d %-10s type=%-6s base=%d",
                 device.id, device.name, device.type, device.reg_base)

    poller = threading.Thread(
        target=poll_forever,
        args=(link, state, _devices, args.poll_interval, _stop),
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
