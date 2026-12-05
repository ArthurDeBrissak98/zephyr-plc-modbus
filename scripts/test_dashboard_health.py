#!/usr/bin/env python3
"""Regression tests for dashboard health reporting (host/dashboard.py).

The bug these lock down: a partial failure used to be invisible. With two
devices configured and only one answering, ``/api/health`` still returned 200,
the UI drew a green "online" dot, and the per-device error was never shown.

No Modbus server is needed: the poller is fed readings directly.

    python3 scripts/test_dashboard_health.py
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "host"))

import dashboard  # noqa: E402

failures = []


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print("[{}] {}{}".format(status, label,
                             " -> {}".format(detail) if detail else ""))
    if not condition:
        failures.append(label)


def reading(device_id, name, error=None):
    ok = error is None
    return {
        "id": device_id,
        "name": name,
        "type": "pump" if device_id == 0 else "valve",
        "unit": "rpm" if device_id == 0 else "%",
        "target": 1000 if ok else None,
        "current": 380 if ok else None,
        "state": 1 if ok else None,
        "state_name": "RUN" if ok else "UNKNOWN",
        "error": error,
    }


def two_devices():
    return [
        dashboard.Device(0, "Pump-1", "pump", 0),
        dashboard.Device(1, "Valve-1", "valve", 10),
    ]


def make_state():
    return dashboard.DashboardState(two_devices(), history_size=10)


def health_client(state):
    """A Flask test client whose /api/health reads the given state."""
    dashboard.state = state
    dashboard.app.config["TESTING"] = True
    return dashboard.app.test_client()


def main():
    # --- 1. both devices answering -> healthy, 200 ------------------------
    state = make_state()
    state.record([reading(0, "Pump-1"), reading(1, "Valve-1")])
    snapshot = state.snapshot()
    check("all devices ok -> status 'ok'", snapshot["status"] == "ok", snapshot["status"])
    check("all devices ok -> connected", snapshot["connected"] is True)
    check("all devices ok -> no error", snapshot["error"] is None, snapshot["error"])
    check("all devices ok -> devices_failed 0",
          snapshot["devices_failed"] == 0, snapshot["devices_failed"])

    response = health_client(state).get("/api/health")
    check("all devices ok -> HTTP 200", response.status_code == 200,
          response.status_code)
    check("all devices ok -> body status 'ok'",
          response.get_json()["status"] == "ok", response.get_json())

    # --- 2. THE BUG: one of two devices failing -> degraded, not online ---
    state = make_state()
    state.record([
        reading(0, "Pump-1"),
        reading(1, "Valve-1", "Valve-1: Modbus read error: Exception Response"),
    ])
    snapshot = state.snapshot()

    check("partial failure -> status 'degraded'",
          snapshot["status"] == "degraded", snapshot["status"])
    check("partial failure -> not reported as fully healthy",
          snapshot["status"] != "ok", snapshot["status"])
    check("partial failure -> connected stays true (link is up)",
          snapshot["connected"] is True)
    check("partial failure -> error is populated",
          snapshot["error"] is not None, snapshot["error"])
    check("partial failure -> devices_ok 1", snapshot["devices_ok"] == 1,
          snapshot["devices_ok"])
    check("partial failure -> devices_failed 1",
          snapshot["devices_failed"] == 1, snapshot["devices_failed"])
    check("partial failure -> failures names the dead device",
          [f["name"] for f in snapshot["failures"]] == ["Valve-1"],
          snapshot["failures"])
    check("partial failure -> healthy device keeps its values",
          snapshot["devices"][0]["target"] == 1000, snapshot["devices"][0])

    response = health_client(state).get("/api/health")
    body = response.get_json()
    check("partial failure -> HTTP 503", response.status_code == 503,
          response.status_code)
    check("partial failure -> body status 'degraded'",
          body["status"] == "degraded", body)
    check("partial failure -> body exposes the failure",
          body["devices_failed"] == 1 and body["error"], body)
    check("partial failure -> body does not claim modbus is down",
          body["modbus_connected"] is True, body)

    # --- 3. nothing answering -> offline, 503 ----------------------------
    state = make_state()
    state.record([reading(0, "Pump-1", "boom"), reading(1, "Valve-1", "boom")])
    snapshot = state.snapshot()
    check("all devices failing -> status 'offline'",
          snapshot["status"] == "offline", snapshot["status"])
    check("all devices failing -> connected false",
          snapshot["connected"] is False)

    response = health_client(state).get("/api/health")
    check("all devices failing -> HTTP 503", response.status_code == 503,
          response.status_code)

    # --- 4. the link itself failing (record_failure) ----------------------
    state = make_state()
    state.record([reading(0, "Pump-1"), reading(1, "Valve-1")])
    state.record_failure("cannot reach Modbus server at 127.0.0.1:1502")
    snapshot = state.snapshot()
    check("link failure -> status 'offline'",
          snapshot["status"] == "offline", snapshot["status"])
    check("link failure -> connected false", snapshot["connected"] is False)
    check("link failure -> error is the link message",
          "cannot reach Modbus server" in (snapshot["error"] or ""),
          snapshot["error"])

    response = health_client(state).get("/api/health")
    check("link failure -> HTTP 503", response.status_code == 503,
          response.status_code)

    # --- 5. before the first poll -> offline, not healthy ----------------
    state = make_state()
    snapshot = state.snapshot()
    check("no poll yet -> status 'offline'",
          snapshot["status"] == "offline", snapshot["status"])
    response = health_client(state).get("/api/health")
    check("no poll yet -> HTTP 503", response.status_code == 503,
          response.status_code)

    # --- 6. recovery: the dead device comes back -> ok again -------------
    state = make_state()
    state.record([reading(0, "Pump-1"), reading(1, "Valve-1", "boom")])
    state.record([reading(0, "Pump-1"), reading(1, "Valve-1")])
    snapshot = state.snapshot()
    check("recovery -> status back to 'ok'",
          snapshot["status"] == "ok", snapshot["status"])
    check("recovery -> error cleared", snapshot["error"] is None,
          snapshot["error"])
    check("recovery -> failures list empty", snapshot["failures"] == [],
          snapshot["failures"])
    response = health_client(state).get("/api/health")
    check("recovery -> HTTP 200 back", response.status_code == 200,
          response.status_code)

    # --- 7. /api/data carries the same verdict ---------------------------
    state = make_state()
    state.record([reading(0, "Pump-1"), reading(1, "Valve-1", "boom")])
    dashboard.state = state
    body = dashboard.app.test_client().get("/api/data").get_json()
    check("/api/data -> status 'degraded'", body["status"] == "degraded",
          body.get("status"))
    check("/api/data -> failures present", len(body["failures"]) == 1,
          body.get("failures"))
    check("/api/data -> error string present", bool(body["error"]),
          body.get("error"))

    # --- 8. edge cases that could silently re-introduce the masking -------
    # An empty error string is falsy but still means "this device failed".
    state = make_state()
    state.record([reading(0, "Pump-1"), reading(1, "Valve-1", "")])
    snapshot = state.snapshot()
    check("empty error string -> still degraded",
          snapshot["status"] == "degraded", snapshot["status"])
    check("empty error string -> counted as failed",
          snapshot["devices_failed"] == 1, snapshot["devices_failed"])

    # A single-device setup that fails must be offline, never "ok".
    state = dashboard.DashboardState([dashboard.Device(0, "Pump-1", "pump", 0)], 5)
    state.record([reading(0, "Pump-1", "boom")])
    check("single device failing -> offline",
          state.snapshot()["status"] == "offline", state.snapshot()["status"])

    # An empty round (no devices) must not be reported as healthy.
    state = make_state()
    state.record([])
    check("empty round -> not 'ok'",
          state.snapshot()["status"] != "ok", state.snapshot()["status"])
    check("empty round -> devices_failed 0",
          state.snapshot()["devices_failed"] == 0,
          state.snapshot()["devices_failed"])

    # A fully successful round must not leave a stale error behind.
    state = make_state()
    state.record([reading(0, "Pump-1"), reading(1, "Valve-1", "boom")])
    state.record([reading(0, "Pump-1"), reading(1, "Valve-1")])
    snapshot = state.snapshot()
    check("recovery -> error not stale", snapshot["error"] is None,
          snapshot["error"])
    check("recovery -> status 'ok' implies no failures",
          snapshot["status"] == "ok" and snapshot["failures"] == [],
          (snapshot["status"], snapshot["failures"]))

    # --- 9. the UI template actually renders the degraded branch ---------
    template = (HERE.parent / "host" / "templates" / "index.html").read_text(
        encoding="utf-8")
    check("template handles 'degraded'", '"degraded"' in template)
    check("template has a degraded dot style", ".dot.degraded" in template)
    check("template no longer calls setLink with a boolean",
          "setLink(false" not in template and "setLink(true" not in template)
    check("template shows the per-device error",
          "entry.error.textContent" in template)

    print()
    if failures:
        print("RESULT: {} check(s) failed: {}".format(
            len(failures), ", ".join(failures)))
        return 1

    print("RESULT: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
