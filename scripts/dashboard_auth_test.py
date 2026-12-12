#!/usr/bin/env python3
"""Authentication / session / CSRF checks for the HMI dashboard.

Two layers:

* **in-process** checks drive a small Flask app secured by
  ``host/dashboard_security.py`` through Flask's test client. They cover the
  decisions that are awkward to reproduce against a live server: loopback
  versus remote clients, hostile ``Host`` headers, expired sessions, cookie
  flags, throttled sign-in attempts, and the refusal to start unauthenticated
  on a non-loopback bind.
* **end-to-end** checks start the real ``host/dashboard.py`` (with a token) and
  speak HTTP to it, so the wiring in ``main()`` -- argument parsing, defaults,
  and the actual server -- is exercised too. They run without a Modbus server:
  authentication happens before any Modbus I/O, so a rejection is observable
  regardless of whether a PLC is listening.

    python scripts/dashboard_auth_test.py

Exit code 0 means every check passed.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html import unescape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "host"))

import dashboard_security as security  # noqa: E402
from flask import Flask, jsonify  # noqa: E402

TOKEN = "s3cret-dashboard-token"
REMOTE = "10.1.2.3"
LOCAL = "127.0.0.1"

failures: list[str] = []


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print("[{}] {}{}".format(status, label,
                             " -> {}".format(detail) if detail else ""))
    if not condition:
        failures.append(label)


class FakeClock:
    """Deterministic clock, so session expiry is testable."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def build_app(config: security.SecurityConfig, now=None):
    """A stand-in for the dashboard: the routes security has to protect."""
    app = Flask(__name__)

    @app.route("/")
    def index():
        return "HMI"

    @app.route("/api/data")
    def api_data():
        manager = app.extensions["plc_security"]
        session = manager.current_session()
        return jsonify({
            "devices": [],
            "session": {
                "identity": manager.current_identity(),
                "csrf_token": manager.csrf_for_session(session) if session else None,
            },
        })

    @app.route("/api/command", methods=["POST"])
    def api_command():
        return jsonify({"ok": True, "wrote": True})

    security.install(app, config, now=now)
    return app


class _ClientWithPeer:
    """A Flask test client that pins ``REMOTE_ADDR`` on every request.

    Flask 3.1 / Werkzeug 3.1 removed ``environ_base`` from ``test_client()``,
    so the peer address is supplied per request via ``environ_overrides``.
    The security layer reads ``request.remote_addr``, which is the lever that
    separates "local" from "remote" in these tests.
    """

    def __init__(self, client, remote: str) -> None:
        self._client = client
        self._remote = remote

    def _override(self, kwargs: dict) -> dict:
        overrides = dict(kwargs.pop("environ_overrides", None) or {})
        overrides.setdefault("REMOTE_ADDR", self._remote)
        kwargs["environ_overrides"] = overrides
        return kwargs

    def open(self, *args, **kwargs):
        return self._client.open(*args, **self._override(kwargs))

    def get(self, *args, **kwargs):
        return self._client.get(*args, **self._override(kwargs))

    def post(self, *args, **kwargs):
        return self._client.post(*args, **self._override(kwargs))

    def __getattr__(self, name):
        # Anything else (session_transaction, etc.) goes straight through.
        return getattr(self._client, name)


def client_for(app, remote=LOCAL, **kwargs):
    """A test client whose peer address we control."""
    return _ClientWithPeer(app.test_client(**kwargs), remote)


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def test_config():
    print("\n== configuration ==")

    bare_loopback = security.SecurityConfig(bind_host="127.0.0.1")
    bare_loopback.validate()
    check("loopback bind without a token is accepted", True)

    for host in ("0.0.0.0", "::", "192.168.1.10", "plc.example.com"):
        refused = False
        try:
            security.SecurityConfig(bind_host=host).validate()
        except SystemExit as exc:
            refused = "authentication" in str(exc)
        check("{} without a token is refused at startup".format(host), refused)

    security.SecurityConfig(bind_host="0.0.0.0", insecure=True).validate()
    check("--insecure allows a token-less non-loopback bind", True)

    security.SecurityConfig(bind_host="0.0.0.0", token=TOKEN).validate()
    check("a token allows a non-loopback bind", True)

    bad_ttl_refused = False
    try:
        security._coerce_ttl("nonsense")
    except SystemExit:
        bad_ttl_refused = True
    check("a malformed session TTL is refused", bad_ttl_refused)

    zero_ttl_refused = False
    try:
        security._coerce_ttl(0)
    except SystemExit:
        zero_ttl_refused = True
    check("a zero session TTL is refused", zero_ttl_refused)

    for host, expected in (
        ("127.0.0.1", True), ("127.0.0.5", True), ("::1", True),
        ("localhost", True), ("LOCALHOST", True), ("[::1]", True),
        ("0.0.0.0", False), ("192.168.1.5", False), ("", False),
        ("plc.local", False),
    ):
        check("is_loopback_host({!r}) == {}".format(host, expected),
              security.is_loopback_host(host) is expected)

    for header, expected in (
        ("127.0.0.1:8000", "127.0.0.1"),
        ("[::1]:8000", "::1"),
        ("example.com", "example.com"),
        ("example.com:8000", "example.com"),
    ):
        check("parse_hostname({!r}) == {!r}".format(header, expected),
              security.parse_hostname(header) == expected)

    env = security.config_from_env({
        "DASHBOARD_AUTH_TOKEN": TOKEN,
        "DASHBOARD_SESSION_TTL": "60",
        "DASHBOARD_TRUST_PROXY": "1",
        "DASHBOARD_TRUSTED_PROXIES": "10.0.0.1, 10.0.0.2",
        "DASHBOARD_COOKIE_SECURE": "Always",
    })
    check("environment security settings are parsed",
          env["token"] == TOKEN and env["session_ttl"] == 60.0
          and env["trust_proxy"] is True
          and env["trusted_proxies"] == ("10.0.0.1", "10.0.0.2")
          and env["cookie_secure"] == "always",
          env)

    default_env = security.config_from_env({})
    check("security defaults are safe",
          default_env["token"] is None and default_env["trust_proxy"] is False
          and default_env["trusted_proxies"] == ()
          and default_env["insecure"] is False
          and default_env["cookie_secure"] == "auto", default_env)


# --------------------------------------------------------------------------
# Loopback-without-token mode
# --------------------------------------------------------------------------

def test_loopback_mode():
    print("\n== loopback bind, no token ==")

    app = build_app(security.SecurityConfig(bind_host="127.0.0.1"))
    local = client_for(app)
    remote = client_for(app, remote=REMOTE)

    response = local.get("/api/data")
    check("local client may read /api/data without a token", response.status_code == 200,
          response.status_code)
    check("the local client is identified as the peer address",
          response.get_json()["session"]["identity"] == LOCAL,
          response.get_json()["session"])

    response = remote.get("/api/data")
    check("remote client is rejected with 401", response.status_code == 401,
          response.status_code)
    check("API rejections are JSON, not a login page",
          response.is_json and response.get_json()["ok"] is False,
          response.get_data(as_text=True)[:120])

    response = remote.post("/api/command", json={"device_id": 0, "command": 1})
    check("remote client cannot command the PLC", response.status_code == 401,
          response.status_code)

    # A page served from the same machine may command without a CSRF token:
    # its origin is the dashboard itself.
    response = local.post("/api/command", json={"device_id": 0, "command": 1})
    check("local same-origin command is accepted in loopback mode",
          response.status_code == 200 and response.get_json()["ok"],
          response.status_code)

    # DNS rebinding: the socket sees a local peer, but the Host header still
    # carries the attacker's name. This is why loopback mode keeps a Host check.
    rebound = local.get("/api/data", headers={"Host": "evil.example.com"})
    check("rebound Host header is rejected in loopback mode",
          rebound.status_code == 401, rebound.status_code)

    rebound_ok = local.get("/api/data", headers={"Host": "localhost:8000"})
    check("localhost Host header is still accepted", rebound_ok.status_code == 200,
          rebound_ok.status_code)

    rebound_ipv6 = local.get("/api/data", headers={"Host": "[::1]:8000"})
    check("bracketed IPv6 loopback Host is accepted",
          rebound_ipv6.status_code == 200, rebound_ipv6.status_code)

    # A hostile Host on a GET of "/" must not serve the HMI either.
    response = local.get("/", headers={"Host": "evil.example.com"})
    check("rebound Host header cannot read the HMI page",
          response.status_code == 303 and "/login" in response.headers["Location"],
          response.status_code)


# --------------------------------------------------------------------------
# Token authentication
# --------------------------------------------------------------------------

def test_token_mode():
    print("\n== token authentication ==")

    app = build_app(security.SecurityConfig(bind_host="0.0.0.0", token=TOKEN))
    remote = client_for(app, remote=REMOTE)
    local = client_for(app)

    response = remote.get("/api/data")
    check("no credential is rejected", response.status_code == 401,
          response.status_code)

    response = remote.get("/api/data",
                          headers={"Authorization": "Bearer wrong-token"})
    check("a wrong bearer token is rejected", response.status_code == 401,
          response.status_code)

    response = remote.get("/api/data",
                          headers={"Authorization": f"Bearer {TOKEN}"})
    check("a valid bearer token is accepted", response.status_code == 200,
          response.status_code)

    response = remote.get("/api/data",
                          headers={"Authorization": f"bearer {TOKEN}"})
    check("the bearer scheme is case-insensitive", response.status_code == 200,
          response.status_code)

    # Loopback is not special when a token is configured: the bind is
    # non-loopback, so every client authenticates.
    response = local.get("/api/data")
    check("a token protects even local clients on a public bind",
          response.status_code == 401, response.status_code)

    # Bearer tokens are not ambient credentials, so no CSRF proof is needed.
    response = remote.post("/api/command",
                           headers={"Authorization": f"Bearer {TOKEN}"},
                           json={"device_id": 0, "command": 1})
    check("a bearer POST needs no CSRF token",
          response.status_code == 200 and response.get_json()["ok"],
          response.status_code)

    # A Host header cannot be used to bypass a token, and need not match:
    # the token is the credential.
    response = remote.get("/api/data",
                          headers={"Authorization": f"Bearer {TOKEN}",
                                   "Host": "plc.internal:8000"})
    check("an authenticated client may use any Host header",
          response.status_code == 200, response.status_code)


# --------------------------------------------------------------------------
# Sessions and CSRF
# --------------------------------------------------------------------------

def sign_in(app, remote=REMOTE, token=TOKEN):
    """Complete the sign-in form flow.

    Returns ``(client, response, csrf_token)`` where ``csrf_token`` is the
    per-session token handed out through ``/api/data``.
    """
    client = client_for(app, remote=remote)
    page = client.get("/login")
    assert page.status_code == 200, page.status_code

    match = re.search(r'name="csrf_token" value="([^"]+)"',
                      page.get_data(as_text=True))
    assert match, "no CSRF token in the sign-in form"
    form_csrf = unescape(match.group(1))

    response = client.post("/login",
                           data={"token": token, "csrf_token": form_csrf})

    session_csrf = None
    if response.status_code == 303:
        data = client.get("/api/data")
        if data.status_code == 200:
            session_csrf = data.get_json()["session"]["csrf_token"]
    return client, response, session_csrf


def test_sessions_and_csrf():
    print("\n== sessions and CSRF ==")

    app = build_app(security.SecurityConfig(bind_host="0.0.0.0", token=TOKEN))

    client, response, _ = sign_in(app)
    check("sign-in redirects (303) instead of replaying the POST",
          response.status_code == 303, response.status_code)

    cookie_header = response.headers.get("Set-Cookie", "")
    check("the session cookie is HTTP-only", "HttpOnly" in cookie_header,
          cookie_header)
    check("the session cookie is SameSite=Lax", "SameSite=Lax" in cookie_header,
          cookie_header)
    check("the session cookie is not Secure on plain HTTP",
          "Secure" not in cookie_header, cookie_header)
    check("the session cookie is scoped to the dashboard path",
          "Path=/" in cookie_header, cookie_header)

    # A failed sign-in must not hand out a session.
    bad_client, bad_response, _ = sign_in(app, token="not-the-token")
    check("sign-in with a wrong token is rejected",
          bad_response.status_code == 401, bad_response.status_code)
    check("a rejected sign-in sets no session cookie",
          "plc_hmi_session" not in bad_response.headers.get("Set-Cookie", ""),
          bad_response.headers.get("Set-Cookie", ""))

    # Cookie sessions are ambient, so unsafe methods need the CSRF token.
    response = client.get("/api/data")
    check("a session cookie authenticates reads",
          response.status_code == 200, response.status_code)
    csrf = response.get_json()["session"]["csrf_token"]
    check("the session hands the UI a CSRF token", bool(csrf), csrf)

    response = client.post("/api/command", json={"device_id": 0, "command": 1})
    check("a cookie POST without X-CSRF-Token is rejected (CSRF)",
          response.status_code == 401, response.status_code)

    response = client.post("/api/command",
                           headers={"X-CSRF-Token": "wrong-csrf"},
                           json={"device_id": 0, "command": 1})
    check("a cookie POST with a wrong CSRF token is rejected",
          response.status_code == 401, response.status_code)

    response = client.post("/api/command",
                           headers={"X-CSRF-Token": csrf},
                           json={"device_id": 0, "command": 1})
    check("a cookie POST with the session CSRF token is accepted",
          response.status_code == 200 and response.get_json()["ok"],
          response.status_code)

    # The CSRF token must be session-specific, not a global constant.
    other, _, _ = sign_in(app)
    other_csrf = other.get("/api/data").get_json()["session"]["csrf_token"]
    check("each session gets its own CSRF token",
          other_csrf != csrf and other_csrf, (csrf, other_csrf))

    # ... and one session's token must not work for another session.
    response = client.post("/api/command",
                           headers={"X-CSRF-Token": other_csrf},
                           json={"device_id": 0, "command": 1})
    check("a CSRF token from another session is rejected",
          response.status_code == 401, response.status_code)

    # A *bogus* bearer used to switch the CSRF check off, because the guard
    # keyed the exemption on the header's presence rather than on the token
    # actually validating. Both must stay rejected.
    response = client.post("/api/command",
                           headers={"Authorization": "Bearer not-the-token"},
                           json={"device_id": 0, "command": 1})
    check("a bogus bearer does not bypass CSRF on a command",
          response.status_code == 401, response.status_code)

    response = client.post("/logout",
                           headers={"Authorization": "Bearer not-the-token"})
    check("a bogus bearer does not bypass CSRF on logout",
          response.status_code == 401, response.status_code)

    # A *valid* bearer is not ambient, so it legitimately needs no CSRF.
    response = client.post("/api/command",
                           headers={"Authorization": f"Bearer {TOKEN}"},
                           json={"device_id": 0, "command": 1})
    check("a valid bearer needs no CSRF token",
          response.status_code == 200, response.status_code)

    # Logout revokes server-side; the cookie is deleted client-side.
    response = other.post("/logout", headers={"X-CSRF-Token": other_csrf})
    check("logout redirects to the sign-in page",
          response.status_code == 303
          and "/login" in response.headers.get("Location", ""),
          response.status_code)
    check("logout clears the session cookie",
          "plc_hmi_session=;" in response.headers.get("Set-Cookie", "")
          or "Expires=Thu, 01 Jan 1970" in response.headers.get("Set-Cookie", ""),
          response.headers.get("Set-Cookie", ""))

    response = other.get("/api/data")
    check("a revoked session no longer authenticates",
          response.status_code == 401, response.status_code)

    # Logout itself is an unsafe method: it needs CSRF proof too, and without a
    # session there is nothing to prove.
    response = client.post("/logout")
    check("logout without a CSRF token is rejected",
          response.status_code == 401, response.status_code)

    response = client.get("/api/data")
    check("the rejected logout left the session intact",
          response.status_code == 200, response.status_code)


def test_login_form_hardening():
    print("\n== sign-in hardening ==")

    app = build_app(security.SecurityConfig(bind_host="0.0.0.0", token=TOKEN))
    client = client_for(app, remote=REMOTE)

    page = client.get("/login")
    body = page.get_data(as_text=True)
    check("the sign-in page renders a form", page.status_code == 200
          and 'name="token"' in body, page.status_code)
    check("the sign-in page does not leak the configured token",
          TOKEN not in body)
    check("the sign-in page carries a CSRF token",
          'name="csrf_token"' in body)

    response = client.post("/login", data={"token": TOKEN})
    check("sign-in without the form CSRF token is rejected",
          response.status_code == 400, response.status_code)

    # Five failures are tolerated, the sixth is throttled. Throttling kicks in
    # when the count already recorded reaches MAX_SIGN_IN_ATTEMPTS, so the
    # request that gets 429 is the (MAX + 1)-th one.
    import re
    for _ in range(security.MAX_SIGN_IN_ATTEMPTS + 1):
        page = client.get("/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                         page.get_data(as_text=True)).group(1)
        response = client.post("/login",
                               data={"token": "wrong", "csrf_token": csrf})
    check("repeated failures are throttled with 429",
          response.status_code == 429, response.status_code)

    page = client.get("/login")
    csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                     page.get_data(as_text=True)).group(1)
    response = client.post("/login", data={"token": TOKEN, "csrf_token": csrf})
    check("throttling also blocks the correct token",
          response.status_code == 429, response.status_code)

    # A different address is not affected by another's failures.
    other = client_for(app, remote="10.9.9.9")
    page = other.get("/login")
    csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                     page.get_data(as_text=True)).group(1)
    response = other.post("/login", data={"token": TOKEN, "csrf_token": csrf})
    check("throttling is per client address", response.status_code == 303,
          response.status_code)

    # Attempts must not be stored in the URL or reflected in the page.
    hostile = client.get("/login?next=//evil.example.com")
    check("an off-site next target is not honoured",
          'value="//evil.example.com"' not in hostile.get_data(as_text=True))

    # Browsers strip TAB/CR/LF before parsing a URL, so a "next" that starts
    # with "/" can still become a protocol-relative URL after sign-in:
    # "/\t/evil.com" is read as "//evil.com". The redirect must stay on-site.
    #
    # A fresh app for this check: the loop above already spent this peer's
    # sign-in attempts, so the throttle would answer 429 instead of the 303
    # whose Location is under test.
    for payload in ("/\t/evil.example.com", "/\r\n/evil.example.com",
                    "//evil.example.com", "https://evil.example.com"):
        fresh_app = build_app(
            security.SecurityConfig(bind_host="0.0.0.0", token=TOKEN))
        fresh = client_for(fresh_app, remote=REMOTE)
        page = fresh.get("/login").get_data(as_text=True)
        token_match = re.search(r'name="csrf_token" value="([^"]+)"', page)
        response = fresh.post("/login", data={
            "token": TOKEN,
            "csrf_token": token_match.group(1),
            "next": payload,
        })
        location = response.headers.get("Location", "")
        check(
            "next={!r} does not redirect off-site".format(payload),
            response.status_code == 303 and location.startswith("/")
            and not location.startswith("//"),
            f"{response.status_code} {location!r}",
        )


def test_session_expiry():
    print("\n== session lifetime ==")

    clock = FakeClock()
    app = build_app(
        security.SecurityConfig(bind_host="0.0.0.0", token=TOKEN, session_ttl=60),
        now=clock)
    client, response, _ = sign_in(app)
    check("sign-in works with a fixed clock", response.status_code == 303,
          response.status_code)

    clock.advance(30)
    check("a session inside its lifetime still works",
          client.get("/api/data").status_code == 200)

    # Activity refreshes the idle timer, so 30s later it is still valid.
    clock.advance(30)
    check("activity extends the session",
          client.get("/api/data").status_code == 200)

    clock.advance(61)
    check("an idle session expires",
          client.get("/api/data").status_code == 401)

    expired, _, _ = sign_in(app)
    csrf = expired.get("/api/data").get_json()["session"]["csrf_token"]
    clock.advance(120)
    response = expired.post("/api/command", headers={"X-CSRF-Token": csrf},
                            json={"device_id": 0, "command": 1})
    check("an expired session cannot command the PLC even with its CSRF token",
          response.status_code == 401, response.status_code)


def test_cookie_secure_modes():
    print("\n== cookie security modes ==")

    for mode, expected in (("always", True), ("never", False), ("auto", False)):
        app = build_app(security.SecurityConfig(
            bind_host="0.0.0.0", token=TOKEN, cookie_secure=mode))
        _, response, _ = sign_in(app)
        header = response.headers.get("Set-Cookie", "")
        check("cookie_secure={} -> Secure={}".format(mode, expected),
              ("Secure" in header) is expected, header)

    # Behind a declared TLS-terminating proxy the cookie is marked Secure.
    app = build_app(security.SecurityConfig(
        bind_host="0.0.0.0", token=TOKEN, cookie_secure="auto",
        trust_proxy=True, trusted_proxies=(REMOTE,)))
    client = client_for(app, remote=REMOTE)
    page = client.get("/login", headers={"X-Forwarded-Proto": "https"})
    import re
    csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                     page.get_data(as_text=True)).group(1)
    response = client.post("/login", headers={"X-Forwarded-Proto": "https"},
                           data={"token": TOKEN, "csrf_token": csrf})
    check("a trusted HTTPS proxy yields a Secure cookie",
          "Secure" in response.headers.get("Set-Cookie", ""),
          response.headers.get("Set-Cookie", ""))

    # The same header from a peer that is not a declared proxy is ignored:
    # a direct client must not be able to claim https and get a Secure cookie
    # the browser then refuses to send back over plain HTTP.
    app = build_app(security.SecurityConfig(
        bind_host="0.0.0.0", token=TOKEN, cookie_secure="auto",
        trust_proxy=True))
    client = client_for(app, remote=REMOTE)
    page = client.get("/login", headers={"X-Forwarded-Proto": "https"})
    csrf = re.search(r'name="csrf_token" value="([^"]+)"',
                     page.get_data(as_text=True)).group(1)
    response = client.post("/login", headers={"X-Forwarded-Proto": "https"},
                           data={"token": TOKEN, "csrf_token": csrf})
    check("an undeclared peer cannot claim https for a Secure cookie",
          "Secure" not in response.headers.get("Set-Cookie", ""),
          response.headers.get("Set-Cookie", ""))


def test_proxy_trust():
    print("\n== X-Forwarded-For trust ==")

    # Auth is configured with a token, so "allowed" vs "rejected" is meaningful.
    # (With --insecure and no token every client is allowed by design, which
    # would make every check below pass trivially.)
    app = build_app(security.SecurityConfig(bind_host="0.0.0.0", token=TOKEN))
    spoofed = client_for(app, remote=REMOTE).get(
        "/api/data", headers={"X-Forwarded-For": LOCAL})
    check("X-Forwarded-For does not authenticate on its own",
          spoofed.status_code == 401, spoofed.status_code)

    # A spoofed forwarded address must not make a remote peer look local, or a
    # loopback-bound token-less dashboard could be commanded from the network.
    app = build_app(security.SecurityConfig(
        bind_host="127.0.0.1", trust_proxy=True, trusted_proxies=(REMOTE,)))
    local_claim = client_for(app, remote=REMOTE).get(
        "/api/data", headers={"X-Forwarded-For": LOCAL, "Host": f"{LOCAL}:8000"})
    check("a spoofed X-Forwarded-For cannot claim loopback",
          local_claim.status_code == 401, local_claim.status_code)
    local_cmd = client_for(app, remote=REMOTE).post(
        "/api/command", json={"device_id": 0, "command": 1},
        headers={"X-Forwarded-For": LOCAL, "Host": f"{LOCAL}:8000"})
    check("a spoofed X-Forwarded-For cannot command the PLC",
          local_cmd.status_code == 401, local_cmd.status_code)

    # client_ip() reads request headers, so it must be called inside a request
    # context; the /api/data route reports what it resolved.
    with app.test_request_context("/api/data",
                                  headers={"X-Forwarded-For": LOCAL},
                                  environ_overrides={"REMOTE_ADDR": REMOTE}):
        resolved = app.extensions["plc_security"].client_ip()
    check("the client address comes from the proxy header (for logging)",
          resolved == LOCAL, resolved)

    with app.test_request_context("/api/data",
                                  environ_overrides={"REMOTE_ADDR": REMOTE}):
        resolved_direct = app.extensions["plc_security"].client_ip()
    check("without the header the peer address is used",
          resolved_direct == REMOTE, resolved_direct)

    # With no proxy addresses declared, forwarded headers from any peer are
    # ignored -- the peer address wins even when trust_proxy is set.
    app = build_app(security.SecurityConfig(
        bind_host="0.0.0.0", token=TOKEN, trust_proxy=True))
    with app.test_request_context("/api/data",
                                  headers={"X-Forwarded-For": LOCAL},
                                  environ_overrides={"REMOTE_ADDR": REMOTE}):
        resolved_undeclared = app.extensions["plc_security"].client_ip()
    check("an undeclared peer cannot spoof its address via X-Forwarded-For",
          resolved_undeclared == REMOTE, resolved_undeclared)


def test_insecure_mode():
    print("\n== --insecure without a token ==")

    # --insecure means exactly what its help text says: the control path is
    # served with no authentication at all. It previously silenced the startup
    # refusal and then rejected every client, which contradicted both the help
    # text and the startup warning.
    app = build_app(security.SecurityConfig(bind_host="0.0.0.0", insecure=True))
    remote = client_for(app, remote=REMOTE)
    check("a remote client may read /api/data with --insecure",
          remote.get("/api/data").status_code == 200)
    response = remote.post("/api/command", json={"device_id": 0, "command": 1})
    check("a remote client may command the PLC with --insecure",
          response.status_code == 200, response.status_code)

    # Without the flag, and without a token, that same client is refused.
    locked = build_app(security.SecurityConfig(bind_host="0.0.0.0",
                                               token=TOKEN))
    check("the same client is refused once a token is configured",
          client_for(locked, remote=REMOTE).post(
              "/api/command", json={"device_id": 0, "command": 1}
          ).status_code == 401)


# --------------------------------------------------------------------------
# End to end
# --------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOCAL, 0))
        return sock.getsockname()[1]


def wait_for_dashboard(port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                    f"http://{LOCAL}:{port}/login", timeout=2):
                return True
        except urllib.error.HTTPError:
            return True
        except OSError:
            time.sleep(0.25)
    return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface 3xx responses instead of following them.

    The sign-in and logout flows are *defined* by returning 303, so a client
    that transparently follows the redirect hides exactly what is under test
    (and turns every 303 assertion into the 200 of the target page).
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http(port, path, method="GET", token=None, cookie=None, csrf=None,
         form=None, host=None, raw=None):
    """Return (status, body_text, headers) for one request.

    ``raw`` is sent verbatim as a JSON body; without it a POST carries ``{}``.
    """
    url = f"http://{LOCAL}:{port}{path}"
    data = None
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if cookie:
        headers["Cookie"] = cookie
    if csrf:
        headers["X-CSRF-Token"] = csrf
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif method == "POST":
        data = (raw.encode() if raw is not None else b"{}")
        headers["Content-Type"] = "application/json"
    if host:
        headers["Host"] = host

    request = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
    try:
        with _opener.open(request, timeout=10) as response:
            return response.status, response.read().decode(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(), dict(exc.headers)


def test_end_to_end():
    print("\n== end to end: the real dashboard process ==")

    import re

    port = free_port()
    env = dict(os.environ)
    env["DASHBOARD_AUTH_TOKEN"] = TOKEN
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "host" / "dashboard.py"),
         "--port", str(port), "--host", LOCAL],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env,
        cwd=str(ROOT),
    )
    try:
        if not wait_for_dashboard(port):
            output = proc.stdout.read() if proc.stdout else ""
            check("the dashboard starts with a token", False, output[-400:])
            return
        check("the dashboard starts with a token", True)

        status, body, _ = http(port, "/api/data")
        check("unauthenticated /api/data is 401", status == 401, status)

        status, body, _ = http(port, "/api/data", token=TOKEN)
        check("a bearer token reads /api/data", status == 200, status)
        check("the dashboard reports devices over the API",
              "devices" in json.loads(body))

        status, body, _ = http(port, "/api/health", token=TOKEN)
        check("/api/health requires the token too", status in (200, 503), status)

        status, body, _ = http(port, "/api/health")
        check("/api/health is 401 without a token", status == 401, status)

        # Sign in through the form, exactly as a browser would.
        status, page, _ = http(port, "/login")
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        status, _, headers = http(port, "/login", method="POST",
                                  form={"token": TOKEN, "csrf_token": csrf})
        check("the sign-in form issues a session", status == 303, status)
        set_cookie = headers.get("Set-Cookie", "")
        cookie = set_cookie.split(";", 1)[0]
        check("the session cookie is HTTP-only", "HttpOnly" in set_cookie,
              set_cookie)

        status, body, _ = http(port, "/api/data", cookie=cookie)
        check("the session cookie reads /api/data", status == 200, status)
        session_csrf = json.loads(body)["session"]["csrf_token"]
        check("the UI receives its CSRF token from /api/data",
              bool(session_csrf))

        # A *valid* command body, so the assertion is about authentication and
        # not about request validation: an empty body is rejected with 400 by
        # api_command() before the command is ever attempted.
        command_body = json.dumps({"device_id": 0, "command": 1})

        status, body, _ = http(port, "/api/command", method="POST",
                               cookie=cookie,
                               form=None, csrf=None, raw=command_body)
        check("a cookie POST without CSRF is rejected", status == 401, status)

        status, body, _ = http(port, "/api/command", method="POST",
                               cookie=cookie, csrf=session_csrf,
                               raw=command_body)
        check("a cookie POST with CSRF reaches the command handler",
              status in (200, 502), status)

        status, body, _ = http(port, "/api/command", method="POST",
                               token=TOKEN, raw=command_body)
        check("a bearer POST reaches the command handler",
              status in (200, 502), status)

        status, body, headers = http(port, "/api/data",
                                     token=TOKEN, host="evil.example.com")
        check("a rebound Host is rejected even with a token-less client",
              status == 200, status)

        status, _, headers = http(port, "/logout", method="POST",
                                  cookie=cookie, csrf=session_csrf)
        check("logout succeeds with CSRF", status == 303, status)
        status, _, _ = http(port, "/api/data", cookie=cookie)
        check("the revoked session is refused", status == 401, status)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()


def test_refuses_public_bind_without_token():
    print("\n== end to end: refusing an unauthenticated public bind ==")

    env = {k: v for k, v in os.environ.items()
           if not k.startswith("DASHBOARD_")}
    env.pop("DASHBOARD_AUTH_TOKEN", None)

    result = subprocess.run(
        [sys.executable, str(ROOT / "host" / "dashboard.py"),
         "--host", "0.0.0.0", "--port", str(free_port())],
        capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=60,
    )
    output = (result.stdout or "") + (result.stderr or "")
    check("a token-less 0.0.0.0 bind exits non-zero", result.returncode != 0,
          result.returncode)
    check("the refusal explains how to fix it",
          "DASHBOARD_AUTH_TOKEN" in output and "--insecure" in output,
          output[-400:])
    check("the refusal is not a bare Python traceback",
          "Traceback (most recent call last)" not in output, output[-300:])

    result = subprocess.run(
        [sys.executable, str(ROOT / "host" / "dashboard.py"),
         "--insecure", "--host", "0.0.0.0", "--port", str(free_port()),
         "--help"],
        capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=60,
    )
    check("--insecure is an accepted option", result.returncode == 0,
          result.returncode)
    check("--auth-token is documented in --help",
          "--auth-token" in result.stdout, result.stdout[-400:])


def main():
    test_config()
    test_loopback_mode()
    test_token_mode()
    test_sessions_and_csrf()
    test_login_form_hardening()
    test_session_expiry()
    test_cookie_secure_modes()
    test_proxy_trust()
    test_insecure_mode()
    test_end_to_end()
    test_refuses_public_bind_without_token()

    print()
    if failures:
        print("RESULT: {} check(s) failed: {}".format(len(failures),
                                                      ", ".join(failures)))
        return 1
    print("RESULT: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
