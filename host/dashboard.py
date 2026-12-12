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
    MODBUS_TIMEOUT    Connect/response timeout  (default 0.5)
    COMMAND_TIMEOUT   Max wait for /api/command (default 2.0)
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
    # `from None`: the actionable message below is the whole point, and the
    # original ImportError traceback only adds noise.
    raise SystemExit(
        "pymodbus is not installed.\n"
        "Install the dashboard dependencies with:\n"
        "    python -m pip install -r host/requirements.txt"
    ) from None

# Authentication, sessions and CSRF for the control path. Imported from the
# sibling module so it stays independently testable.
from dashboard_security import (  # noqa: E402
    SecurityConfig,
    config_from_env,
    install as install_security,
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

# A stalled device must not be able to freeze the dashboard. pymodbus defaults
# to timeout=3 with retries=3, i.e. up to four 3s attempts per transaction --
# ~12s while the link lock is held, which /api/command would have to sit out.
# A healthy server on a LAN answers in single-digit milliseconds, so a short
# timeout with no retries is plenty; the poller retries by simply polling
# again, and a command is retried by the user.
MODBUS_TIMEOUT = float(os.environ.get("MODBUS_TIMEOUT", "0.5"))
MODBUS_RETRIES = int(os.environ.get("MODBUS_RETRIES", "0"))

# Upper bound on how long an HTTP command handler waits for the link. The
# poller may be mid-transaction when a command arrives; past this we answer
# 503 instead of holding the request open for a whole poll round.
COMMAND_TIMEOUT = float(os.environ.get("COMMAND_TIMEOUT", "2.0"))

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

# Overall dashboard health, reported by /api/data and /api/health.
#   ok       - every configured device answered the last poll
#   degraded - the link is up but at least one device failed
#   offline  - nothing answered (no round completed yet, or the link is down)
STATUS_OK = "ok"
STATUS_DEGRADED = "degraded"
STATUS_OFFLINE = "offline"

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
    seen_windows: list[tuple[int, int, int]] = []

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

        # Compare the whole register window, not just the base: two devices may
        # have different bases and still overlap (bases 0 and 2 both use
        # register 2). The firmware refuses exactly this layout with k_panic in
        # devices_validate(), so accepting it here would validate a config the
        # PLC will not boot from -- and would alias registers if it did.
        low = reg_base
        high = reg_base + REG_COMMAND
        for other_id, other_low, other_high in seen_windows:
            if low <= other_high and other_low <= high:
                raise SystemExit(
                    f"{where}: register window {low}..{high} overlaps device "
                    f"id {other_id} ({other_low}..{other_high}); each device "
                    f"owns reg_base+0..{REG_COMMAND}"
                )

        seen_ids.add(device_id)
        seen_windows.append((device_id, low, high))
        devices.append(Device(device_id, name, type_, reg_base))

    if not devices:
        raise SystemExit(f"{path}: no devices defined")

    return devices


# --------------------------------------------------------------------------
# Modbus access
# --------------------------------------------------------------------------

class ModbusLinkBusy(RuntimeError):
    """The link was busy for longer than the caller was willing to wait."""


class ModbusLink:
    """Thread-safe wrapper around the pymodbus TCP client.

    Three things shape this class:

    * pymodbus clients are not safe to use from several threads at once, and
      both the polling thread and the HTTP request handlers talk to the
      server, so every transaction is serialized with a lock.

    * The lock is held across real network I/O, so the client is configured
      with a short timeout and no retries. With pymodbus' defaults
      (timeout=3, retries=3) a single unresponsive device costs four 3s
      attempts -- ~12s of held lock, which every HTTP command handler behind
      it would have to wait out. `read_device`/`write_command` therefore
      take the lock with a deadline (`COMMAND_TIMEOUT`) and raise
      `ModbusLinkBusy` rather than queue up behind a stalled poll.

    * The Zephyr server accepts and serves one TCP connection at a time
      (its accept loop handles a client until it disconnects). Holding a
      persistent connection would therefore lock out every other Modbus
      client -- `scripts/smoke_test.py`, for instance. To stay a good
      citizen, the connection is opened per transaction and closed again,
      so the server is free between polls.
    """

    def __init__(self, host: str, port: int, unit_id: int,
                 timeout: float = MODBUS_TIMEOUT,
                 retries: int = MODBUS_RETRIES,
                 lock_timeout: float = COMMAND_TIMEOUT) -> None:
        self._host = host
        self._port = port
        self._unit_id = unit_id
        self._timeout = timeout
        self._lock_timeout = lock_timeout
        self._lock = threading.Lock()
        self._client = ModbusTcpClient(
            host, port=port, timeout=timeout, retries=retries
        )
        self._device_kwarg = self._detect_device_kwarg()

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._port

    @property
    def timeout(self) -> float:
        return self._timeout

    @property
    def lock_timeout(self) -> float:
        return self._lock_timeout

    def _acquire(self) -> None:
        """Take the link lock, giving up instead of queueing indefinitely."""
        if not self._lock.acquire(timeout=self._lock_timeout):
            raise ModbusLinkBusy(
                f"Modbus link busy for more than {self._lock_timeout:g}s"
            )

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
        self._acquire()
        try:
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
        finally:
            self._lock.release()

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
        self._acquire()
        try:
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
        finally:
            self._lock.release()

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
        self._status = STATUS_OFFLINE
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

            # Presence, not truthiness: an error with an empty message still
            # means the device failed, and the UI treats it the same way.
            failures = [r for r in readings if r["error"] is not None]
            answered = len(readings) - len(failures)

            # A round where some devices answered is degraded, not healthy:
            # reporting it as plain "up" would hide a dead device behind the
            # one device that still replies.
            if not readings or not answered:
                self._status = STATUS_OFFLINE
            elif failures:
                self._status = STATUS_DEGRADED
            else:
                self._status = STATUS_OK

            self._connected = answered > 0
            self._error = failures[0]["error"] if failures else None
            self._polls += 1

    def record_failure(self, message: str) -> None:
        with self._lock:
            self._connected = False
            self._status = STATUS_OFFLINE
            self._error = message

            # The link is down, so the last per-device readings are no longer
            # live. Keeping them made the snapshot report status="offline"
            # while each device still said state_name="RUN" with error=None,
            # and the UI only treats a card as offline when `error` is set --
            # so the header said offline and the cards said RUN.
            self._latest = [
                {**reading, "error": message or "link down"}
                for reading in self._latest
            ]

    def snapshot(self) -> dict:
        with self._lock:
            failed = [r for r in self._latest if r["error"] is not None]
            return {
                "status": self._status,
                "connected": self._connected,
                "error": self._error,
                "polls": self._polls,
                "devices_ok": len(self._latest) - len(failed),
                "devices_failed": len(failed),
                "failures": [
                    {"id": r["id"], "name": r["name"], "error": r["error"]}
                    for r in failed
                ],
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
    payload["session"] = _session_info()
    return jsonify(payload)


def _session_info() -> dict:
    """How this request was authenticated, plus its CSRF token.

    The browser UI needs the CSRF token to send state-changing requests over
    its cookie session. Bearer-token and credential-less loopback clients have
    no session, so the token is None for them and no CSRF header is required.
    """
    manager = app.extensions.get("plc_security")
    if manager is None:
        return {"identity": None, "csrf_token": None}

    session = manager.current_session()
    return {
        "identity": manager.current_identity(),
        "csrf_token": manager.csrf_for_session(session) if session else None,
    }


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
    except ModbusLinkBusy as exc:
        # The poller is mid-transaction with a slow or dead server. Failing
        # fast beats holding the request open behind it.
        log.warning("Command %s to %s rejected: %s",
                    raw_command, device.name, exc)
        return jsonify({"ok": False, "error": str(exc)}), 503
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
    status = snapshot["status"]
    # Degraded means at least one device is unreachable, so the dashboard is
    # not healthy even though the Modbus link itself still answers. Returning
    # 200 here would let a monitor treat a half-dead plant as fine.
    return jsonify({
        "status": status,
        "modbus_connected": snapshot["connected"],
        "polls": snapshot["polls"],
        "devices": len(_devices),
        "devices_ok": snapshot["devices_ok"],
        "devices_failed": snapshot["devices_failed"],
        "failures": snapshot["failures"],
        "error": snapshot["error"],
    }), (200 if status == STATUS_OK else 503)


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
    parser.add_argument("--modbus-timeout", type=float, default=MODBUS_TIMEOUT,
                        help="Modbus connect/response timeout, seconds")
    parser.add_argument("--modbus-retries", type=int, default=MODBUS_RETRIES,
                        help="Modbus retries per transaction (0 = none)")
    parser.add_argument("--command-timeout", type=float,
                        default=COMMAND_TIMEOUT,
                        help="Max seconds /api/command waits for the link")

    # Control-path authentication. Defaults come from the DASHBOARD_* env vars
    # resolved by dashboard_security.config_from_env().
    security_env = config_from_env(os.environ)
    parser.add_argument("--auth-token", default=security_env["token"],
                        help="Bearer token required for the control path "
                             "(env DASHBOARD_AUTH_TOKEN)")
    parser.add_argument("--session-ttl", type=float,
                        default=security_env["session_ttl"],
                        help="Browser session lifetime, seconds "
                             "(env DASHBOARD_SESSION_TTL)")
    parser.add_argument("--cookie-secure",
                        choices=("auto", "always", "never"),
                        default=security_env["cookie_secure"],
                        help="Secure flag on the session cookie "
                             "(env DASHBOARD_COOKIE_SECURE)")
    parser.add_argument("--trust-proxy", action="store_true",
                        default=security_env["trust_proxy"],
                        help="Trust X-Forwarded-For/-Proto from a reverse "
                             "proxy (env DASHBOARD_TRUST_PROXY)")
    parser.add_argument("--trusted-proxy", action="append", default=None,
                        metavar="IP",
                        help="Peer address of a trusted reverse proxy; repeat "
                             "for several (env DASHBOARD_TRUSTED_PROXIES). "
                             "Forwarded headers are only honoured from these "
                             "peers")
    parser.add_argument("--insecure", action="store_true",
                        default=security_env["insecure"],
                        help="Serve the control path with no authentication "
                             "even on a non-loopback bind (UNSAFE)")
    args = parser.parse_args(argv)
    if args.trusted_proxy is None:
        # No --trusted-proxy on the command line: fall back to the
        # comma-separated DASHBOARD_TRUSTED_PROXIES environment setting.
        args.trusted_proxy = list(security_env["trusted_proxies"])
    return args


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)

    # Route handlers and the poller read these module-level objects, so
    # rebuild them here where the command-line options are known.
    global link, state, _devices, _devices_by_id

    _devices = load_devices(args.config)
    _devices_by_id = {device.id: device for device in _devices}

    link = ModbusLink(
        args.modbus_host,
        args.modbus_port,
        args.unit_id,
        timeout=args.modbus_timeout,
        retries=args.modbus_retries,
        lock_timeout=args.command_timeout,
    )
    state = DashboardState(_devices, args.history_size)
    app.config["UI_REFRESH"] = args.ui_refresh
    app.config["HISTORY_SIZE"] = args.history_size

    # Refuse to expose the control path before anything is served: a
    # non-loopback bind without a token would let anyone who can reach the
    # port start and stop the PLC. SecurityConfig.validate() raises
    # SecurityConfigError (a SystemExit) here unless --insecure was given.
    security_config = SecurityConfig(
        bind_host=args.host,
        token=args.auth_token,
        session_ttl=args.session_ttl,
        cookie_secure=args.cookie_secure,
        trust_proxy=args.trust_proxy,
        trusted_proxies=tuple(args.trusted_proxy),
        insecure=args.insecure,
    )
    install_security(app, security_config)

    log.info("Loaded %d device(s) from %s", len(_devices), args.config)
    for device in _devices:
        log.info("  id=%d %-10s type=%-6s base=%d",
                 device.id, device.name, device.type, device.reg_base)
    log.info("Modbus timeout %.2fs, retries %d, command lock wait %.2fs",
             args.modbus_timeout, args.modbus_retries, args.command_timeout)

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
