#!/usr/bin/env python3
"""Authentication, sessions and CSRF protection for the HMI dashboard.

The dashboard's ``/api/command`` endpoint writes to a PLC. That makes its HTTP
surface a *control path*, and a control path needs three things the bare Flask
app did not have:

* **authentication** -- a shared token proving the caller may command the
  plant, accepted either as ``Authorization: Bearer <token>`` or through the
  sign-in form;
* **sessions** -- an HTTP-only cookie, so the browser UI never has to keep the
  token somewhere JavaScript (i.e. any XSS) can read;
* **CSRF protection** -- a cookie is an *ambient* credential: the browser
  attaches it to any request, including one forged by a page on another site.
  Every unsafe request made with a cookie must therefore also carry the
  session's CSRF token. A bearer token is not ambient and needs no such proof.

Why not ``flask_login`` / ``flask_wtf``? The dashboard has one shared secret
and one in-memory session table. Pulling in two frameworks -- plus the secret
key management, login machinery and CSRF plumbing they bring -- would dwarf the
code it replaces, and add host dependencies to a repository whose only host
requirement is Flask and pymodbus. This module uses the standard library plus
the Flask that is already required by ``host/requirements.txt``.

All state is process-local and memory-only: restarting the dashboard revokes
every session, and a session expires after ``session_ttl`` idle seconds. The
token is compared with :func:`hmac.compare_digest` and is never logged or
echoed back in a response body.

See :class:`SecurityConfig` for the settings, and :func:`install` for how the
checks are attached to the Flask app.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from flask import (
    Flask,
    jsonify,
    redirect,
    render_template_string,
    request,
    url_for,
)

log = logging.getLogger("dashboard.security")

# Header used by API clients: curl, scripts, the CI smoke test.
TOKEN_HEADER = "Authorization"
BEARER_PREFIX = "bearer "
# Per-session, non-ambient proof required on unsafe methods.
CSRF_HEADER = "X-CSRF-Token"
CSRF_FIELD = "csrf_token"

SESSION_COOKIE_NAME = "plc_hmi_session"
SESSION_COOKIE_PATH = "/"

DEFAULT_SESSION_TTL = 3600.0
MAX_SESSION_TTL = 30 * 24 * 3600.0

# Sign-in throttling: five failures per address per window.
MAX_SIGN_IN_ATTEMPTS = 5
SIGN_IN_WINDOW = 300.0

# Endpoints reachable before authenticating; everything else is guarded.
#
# `logout` is deliberately NOT here. It is a state change, and a cross-site
# POST to it would let any page on the internet sign the operator out. It
# therefore goes through the normal guard, which requires CSRF proof for a
# cookie-borne session.
PUBLIC_ENDPOINTS = frozenset({"login", "static"})

# Kept here instead of in a templates/ file to avoid colliding with the HMI
# template, and instead of a template engine because one small page does not
# justify a dependency. Nothing but constants is interpolated.
LOGIN_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PLC HMI — sign in</title>
<style>
  :root {
    --bg: #0d1117; --panel: #161b22; --border: #30363d; --text: #e6edf3;
    --muted: #8b949e; --red: #f85149; --accent: #58a6ff;
    --font: "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    background: var(--bg); color: var(--text); font-family: var(--font);
  }
  form {
    width: min(360px, 92vw); background: var(--panel); padding: 28px;
    border: 1px solid var(--border); border-radius: 10px;
  }
  h1 { margin: 0 0 6px; font-size: 17px; font-weight: 600; }
  p.hint { margin: 0 0 20px; font-size: 13px; color: var(--muted); }
  label {
    display: block; font-size: 10px; text-transform: uppercase;
    letter-spacing: 1.1px; color: var(--muted); margin-bottom: 6px;
  }
  input {
    width: 100%; padding: 10px 12px; margin-bottom: 18px; font-size: 15px;
    color: var(--text); background: #0d1117; border: 1px solid var(--border);
    border-radius: 6px; font-family: var(--font);
  }
  input:focus { outline: none; border-color: var(--accent); }
  button {
    width: 100%; padding: 10px; font-size: 13px; font-weight: 600;
    letter-spacing: .5px; color: var(--text); background: #1c2128;
    border: 1px solid var(--border); border-radius: 6px; cursor: pointer;
  }
  button:hover { border-color: var(--accent); color: var(--accent); }
  .error { margin: 0 0 16px; font-size: 13px; color: var(--red); }
</style>
</head>
<body>
<form method="post" action="{{ action }}">
  <h1>PLC HMI</h1>
  <p class="hint">Sign in with the dashboard token.</p>
  {% if error %}<p class="error">{{ error }}</p>{% endif %}
  <label for="token">Token</label>
  <input id="token" name="token" type="password" autocomplete="current-password"
         autofocus required>
  <input type="hidden" name="{{ csrf_field }}" value="{{ csrf_token }}">
  <input type="hidden" name="next" value="{{ next }}">
  <button type="submit">Sign in</button>
</form>
</body>
</html>
"""


class SecurityConfigError(SystemExit):
    """A configuration that would expose the control path. Startup stops."""


def is_loopback_host(host: str) -> bool:
    """True when ``host`` names this machine's loopback interface.

    ``localhost`` counts as a name for loopback. Anything else -- ``0.0.0.0``,
    ``::``, a LAN address, an arbitrary hostname -- does not, because the bind
    is what decides who can reach the control path.
    """
    if not host:
        return False

    text = host.strip().strip("[]")
    if text.lower() == "localhost":
        return True

    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def parse_hostname(host_header: str) -> str:
    """Host part of a ``Host`` header, without the port.

    Handles both ``example.com:8000`` and the bracketed IPv6 form
    ``[::1]:8000``.
    """
    text = (host_header or "").strip()
    if text.startswith("["):  # [::1]:8000
        return text[1:].split("]", 1)[0]
    if text.count(":") == 1:  # host:port
        return text.split(":", 1)[0]
    return text


def _coerce_ttl(value: object) -> float:
    try:
        ttl = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise SecurityConfigError(
            f"DASHBOARD_SESSION_TTL must be a number of seconds, got {value!r}"
        ) from None
    if ttl <= 0:
        raise SecurityConfigError(
            "DASHBOARD_SESSION_TTL must be greater than zero"
        )
    if ttl > MAX_SESSION_TTL:
        raise SecurityConfigError(
            "DASHBOARD_SESSION_TTL must be at most "
            f"{MAX_SESSION_TTL:.0f} seconds"
        )
    return ttl


@dataclass(frozen=True)
class SecurityConfig:
    """Resolved authentication settings for one dashboard process."""

    bind_host: str = "127.0.0.1"
    token: str | None = None
    session_ttl: float = DEFAULT_SESSION_TTL
    cookie_secure: str = "auto"
    trust_proxy: bool = False
    # Peer addresses (exact IPs) of the reverse proxies whose forwarded
    # headers are honoured. Empty means no peer is trusted: with
    # ``trust_proxy`` set but no addresses declared, X-Forwarded-For/-Proto
    # are ignored rather than accepted from anyone.
    trusted_proxies: tuple[str, ...] = ()
    insecure: bool = False

    @property
    def loopback_bind(self) -> bool:
        return is_loopback_host(self.bind_host)

    @property
    def has_token(self) -> bool:
        return bool(self.token)

    @property
    def token_required(self) -> bool:
        """A token must be configured for this configuration to be safe.

        Only a token-less *loopback* bind may serve the control path without
        one, because such a socket is reachable from this machine alone.
        """
        return not (self.loopback_bind and not self.insecure)

    def validate(self) -> None:
        """Refuse to start a configuration that exposes the control path.

        A configured token *is* the authentication, so a non-loopback bind with
        a token is safe and must start. Only a bind that is both non-loopback
        and token-less exposes the control path, and that is refused unless the
        operator explicitly accepted the risk with ``--insecure``.
        """
        if not self.token_required:
            # Token-less loopback bind: reachable from this machine only.
            return
        if self.has_token:
            # The token is what remote clients must present.
            return
        if self.insecure:
            log.warning(
                "DASHBOARD_INSECURE/--insecure with no token on %s: any client "
                "that can reach the port can command the PLC",
                self.bind_host,
            )
            return
        raise SecurityConfigError(
            "refusing to serve the control path without authentication on "
            f"{self.bind_host!r}:\n"
            "  * set a token:  DASHBOARD_AUTH_TOKEN=<secret> "
            "(or pass --auth-token), or\n"
            "  * keep the dashboard on loopback:  --host 127.0.0.1, or\n"
            "  * accept the risk explicitly:  --insecure"
        )


class SecurityManager:
    """Token check, session store and CSRF enforcement for one Flask app."""

    def __init__(self, config: SecurityConfig,
                 now: Callable[[], float] = time.time) -> None:
        config.validate()

        self.config = config
        self._now = now
        self._lock = threading.Lock()
        self._sessions: dict[str, dict] = {}
        self._attempts: dict[str, list[float]] = {}
        self._warned_peers: set[str] = set()

        # Bound to this process only, so restarting invalidates sign-in CSRF
        # tokens and every live session.
        self._process_nonce = secrets.token_urlsafe(32)

    # -- token handling ---------------------------------------------------

    @property
    def has_token(self) -> bool:
        return self.config.has_token

    def token_matches(self, candidate: object) -> bool:
        """Constant-time token comparison, so failures leak no timing signal.

        The comparison is done on UTF-8 bytes rather than on ``str``:
        ``hmac.compare_digest`` raises ``TypeError`` for non-ASCII strings, and
        an unauthenticated client could otherwise turn a bad credential into an
        HTTP 500 -- which also bypassed the sign-in throttle, because the
        exception fired before the failure was counted.
        """
        expected = self.config.token
        if not expected or not isinstance(candidate, str):
            return False

        try:
            return hmac.compare_digest(
                candidate.encode("utf-8"), expected.encode("utf-8")
            )
        except (TypeError, UnicodeError):
            return False

    def extract_bearer(self) -> str | None:
        header = request.headers.get(TOKEN_HEADER, "")
        if not header.lower().startswith(BEARER_PREFIX):
            return None
        return header[len(BEARER_PREFIX):].strip() or None

    def has_valid_bearer(self) -> bool:
        """Whether the request carries a bearer token that actually validates.

        CSRF is skipped for bearer-authenticated requests on the grounds that a
        token is not ambient -- a third-party page cannot make the browser send
        one. That reasoning only holds if the token is *valid*: keying the
        exemption off the mere presence of the header let any client disable
        the CSRF check with ``Authorization: Bearer garbage``.
        """
        bearer = self.extract_bearer()
        return bearer is not None and self.token_matches(bearer)

    def _presented_tokens(self) -> list[str]:
        """Every token the request offers, in the order we trust them."""
        presented = []
        bearer = self.extract_bearer()
        if bearer:
            presented.append(bearer)

        form = request.form
        if form.get("token"):
            presented.append(form["token"])

        return presented

    def authorize(self) -> bool:
        """True when the request may act.

        Three credentials are accepted:

        * a bearer token (API clients: curl, scripts, CI);
        * a live session cookie (the browser UI, obtained through ``/login``);
        * on a token-less *loopback* bind, any request from this machine --
          which keeps the out-of-the-box ``--host 127.0.0.1`` workflow
          (open the page, click START) working without a credential. A
          non-loopback bind always requires a token, enforced at startup.

        The session cookie must be checked here, not only in the CSRF step:
        once a token is configured, ``has_token`` is true for every request, so
        without this the cookie obtained from ``/login`` could never
        authenticate anything and the browser UI would always get a 401.
        """
        for candidate in self._presented_tokens():
            if self.token_matches(candidate):
                return True

        if self.current_session() is not None:
            return True

        # ``--insecure`` exists to run with the control path deliberately
        # unauthenticated. Without this branch the flag only silenced the
        # startup check and then refused everybody -- including the operator's
        # own machine -- while the log claimed the opposite.
        if self.config.insecure and not self.has_token:
            return True

        if self.has_token:
            return False

        return self.config.loopback_bind and self._is_local_request()

    # -- client origin ----------------------------------------------------

    def client_ip(self) -> str:
        """Origin address of the request.

        ``X-Forwarded-For`` is only consulted when the operator has declared a
        reverse proxy in front of the dashboard *and* the TCP peer is one of
        the declared proxy addresses; otherwise the header is just something
        the client made up.
        """
        if self.config.trust_proxy and self._from_trusted_proxy():
            forwarded = request.headers.get("X-Forwarded-For", "")
            if forwarded:
                # Left-most entry is the original client when each proxy
                # appends rather than replaces.
                return forwarded.split(",")[0].strip()

        return request.remote_addr or ""

    def _from_trusted_proxy(self) -> bool:
        """Whether the TCP peer is one of the operator-declared proxy addresses.

        Forwarded headers are only meaningful from a peer the operator has
        named as a proxy (``--trusted-proxy`` / ``DASHBOARD_TRUSTED_PROXIES``).
        A client connecting directly to the dashboard can set
        ``X-Forwarded-For``/``X-Forwarded-Proto`` to anything; trusting those
        from any peer let a remote client spoof its origin and, for the
        proto header, get a Secure cookie the browser then refused to send
        back over plain HTTP.
        """
        peer = request.remote_addr or ""
        return bool(peer) and peer in self.config.trusted_proxies

    def _is_local_request(self) -> bool:
        """Whether the TCP peer is this machine.

        Deliberately uses ``request.remote_addr`` and never ``client_ip()``:
        the latter consults ``X-Forwarded-For`` when ``--trust-proxy`` is set,
        and that header is client-controlled. Deciding "this is the local
        operator" from it let a remote client send
        ``X-Forwarded-For: 127.0.0.1`` and command the PLC on a loopback-bound,
        token-less dashboard -- the exact opposite of what this rule is for.
        ``client_ip()`` remains the right source for logging and throttling.
        """
        peer = request.remote_addr or ""
        if is_loopback_host(peer):
            return True
        # A loopback-bound socket is only reachable from this machine, so a
        # missing peer address is treated as local rather than locking the
        # operator out of their own dashboard.
        return not peer

    def host_header_allowed(self) -> bool:
        """DNS-rebinding guard for the credential-less loopback mode.

        A page on the internet can make the browser resolve its own hostname to
        ``127.0.0.1``. From the socket's point of view the request then comes
        from this machine, so the "local client" rule above would happily serve
        it -- and, being same-origin as far as the browser is concerned, the
        attacker's script could *read* the responses. Requiring the ``Host``
        header to name loopback closes that: after a rebind the browser still
        sends the attacker's hostname.

        Only enforced when no token is configured, because a token-authenticated
        client has already proven itself and may legitimately use any Host.
        """
        if self.has_token or not self.config.loopback_bind:
            return True

        hostname = parse_hostname(request.headers.get("Host", ""))
        return is_loopback_host(hostname)

    def _log_denial(self, reason: str) -> None:
        peer = self.client_ip() or "unknown"
        with self._lock:
            first = peer not in self._warned_peers
            self._warned_peers.add(peer)
        if first:
            log.warning(
                "Rejected %s %s from %s: %s (further rejections from this "
                "address are logged at debug level)",
                request.method, request.path, peer, reason,
            )
        else:
            log.debug("Rejected %s %s from %s: %s",
                      request.method, request.path, peer, reason)

    # -- sessions ---------------------------------------------------------

    def _prune_sessions(self) -> None:
        """Drop expired sessions. Caller must hold the lock."""
        now = self._now()
        for sid in [sid for sid, session in self._sessions.items()
                    if session["expires_at"] <= now]:
            del self._sessions[sid]

    def create_session(self) -> tuple[str, str]:
        """Create a session; return its cookie value and its CSRF token."""
        csrf = secrets.token_urlsafe(32)
        sid = secrets.token_urlsafe(32)
        with self._lock:
            self._prune_sessions()
            self._sessions[sid] = {
                "expires_at": self._now() + self.config.session_ttl,
                "csrf": csrf,
                "created_from": self.client_ip(),
            }
        log.info("Session started from %s", self.client_ip() or "unknown")
        return sid, csrf

    def lookup_session(self, sid: str | None) -> dict | None:
        """Return the live session for ``sid``, or None if unknown/expired."""
        if not sid:
            return None

        with self._lock:
            session = self._sessions.get(sid)
            if session is None:
                return None
            if session["expires_at"] <= self._now():
                del self._sessions[sid]
                return None
            # Idle timeout, refreshed by activity: an operator watching the HMI
            # stays signed in; an abandoned browser does not stay signed in
            # forever.
            session["expires_at"] = self._now() + self.config.session_ttl
            return session

    def destroy_session(self, sid: str | None) -> bool:
        if not sid:
            return False
        with self._lock:
            return self._sessions.pop(sid, None) is not None

    def cookie_session_id(self) -> str | None:
        """The session id carried by the request cookie, if any.

        ``request.cookies.get(name)`` already yields the cookie *value*, so it
        is used directly. Re-parsing it as a ``Cookie`` header (as an earlier
        version did) always produced an empty jar -- the value carries no
        ``name=`` prefix -- so every cookie-authenticated request was rejected.
        """
        raw = request.cookies.get(SESSION_COOKIE_NAME)
        if not raw:
            return None
        return raw

    def current_session(self) -> dict | None:
        return self.lookup_session(self.cookie_session_id())

    def current_identity(self) -> str:
        """Human-readable origin, for logs and API payloads."""
        peer = self.client_ip() or "unknown"
        return f"session@{peer}" if self.current_session() else peer

    # -- CSRF -------------------------------------------------------------

    def csrf_for_session(self, session: dict) -> str:
        return session.get("csrf", "")

    def csrf_ok(self, session: dict | None) -> bool:
        """Whether the request carries the CSRF token of ``session``.

        The token is accepted from the ``X-CSRF-Token`` header (the UI) or from
        a ``csrf_token`` form field (a plain HTML form, if one is ever added).
        """
        if session is None:
            return False

        expected = self.csrf_for_session(session)
        supplied = (request.headers.get(CSRF_HEADER)
                    or request.form.get(CSRF_FIELD)
                    or "")
        if not expected or not supplied:
            return False

        try:
            return hmac.compare_digest(
                expected.encode("utf-8"), supplied.encode("utf-8")
            )
        except UnicodeError:
            return False

    def sign_in_csrf(self) -> str:
        """CSRF token for the sign-in form itself.

        Derived from a per-process nonce, so it cannot be replayed after a
        restart, and it is not bound to a session because there is none yet.
        """
        return hmac.new(
            self._process_nonce.encode("utf-8"), b"sign-in", "sha256"
        ).hexdigest()

    def sign_in_csrf_ok(self, supplied: object) -> bool:
        if not isinstance(supplied, str) or not supplied:
            return False
        expected = self.sign_in_csrf()
        return hmac.compare_digest(
            expected.encode("utf-8"), supplied.encode("utf-8")
        )

    # -- sign-in throttling -----------------------------------------------

    def sign_in_throttled(self) -> bool:
        peer = self.client_ip() or "unknown"
        now = self._now()
        with self._lock:
            recent = [t for t in self._attempts.get(peer, [])
                      if now - t < SIGN_IN_WINDOW]
            self._attempts[peer] = recent
            return len(recent) >= MAX_SIGN_IN_ATTEMPTS

    def note_failed_sign_in(self) -> None:
        peer = self.client_ip() or "unknown"
        now = self._now()
        with self._lock:
            attempts = [t for t in self._attempts.get(peer, [])
                        if now - t < SIGN_IN_WINDOW]
            attempts.append(now)
            self._attempts[peer] = attempts
        log.warning("Failed sign-in from %s", peer)

    # -- cookies ----------------------------------------------------------

    def cookie_secure(self) -> bool:
        """Whether to mark the session cookie ``Secure``.

        ``auto`` follows the scheme the request arrived with, so an HTTPS
        reverse proxy (declared with ``--trust-proxy``) yields a Secure cookie
        while plain-HTTP loopback use still works.

        ``X-Forwarded-Proto`` is only honoured from a *peer that is itself the
        declared proxy*. Trusting it from any peer let a client speaking plain
        HTTP to the dashboard claim ``https`` and get a Secure cookie, which the
        browser then refused to send back over HTTP -- signing the operator out
        on every request.
        """
        mode = (self.config.cookie_secure or "auto").lower()
        if mode == "always":
            return True
        if mode == "never":
            return False
        if self.config.trust_proxy and self._from_trusted_proxy():
            proto = request.headers.get("X-Forwarded-Proto", "")
            if proto:
                return proto.split(",")[0].strip().lower() == "https"
        return request.is_secure

    def session_cookie_kwargs(self) -> dict:
        return {
            "httponly": True,
            "samesite": "Lax",
            "secure": self.cookie_secure(),
            "path": SESSION_COOKIE_PATH,
            "max_age": int(self.config.session_ttl),
        }

    # -- endpoints --------------------------------------------------------

    def safe_next(self) -> str:
        """Requested post-sign-in destination, restricted to this dashboard.

        A target is accepted only when it is a path on this site. ``//host``
        and absolute URLs are rejected explicitly, and so is any control
        character: browsers strip TAB, CR and LF from a URL before parsing it,
        so ``/\\t/evil.com`` would become the protocol-relative ``//evil.com``
        and send the operator off-site straight after authenticating. Werkzeug
        only refuses CR/LF in ``Location``, not TAB.
        """
        target = request.values.get("next", "") or ""

        if any(ch < " " or ch == "\x7f" or ch == "\\" for ch in target):
            log.warning("Refusing next target with control characters: %r",
                        target)
            return "/"

        if target.startswith("/") and not target.startswith("//"):
            return target
        return "/"

    def login(self):
        """Serve and process the sign-in form.

        GET only renders the form (or signs in a caller that already presents a
        valid token); POST is the only way to turn a token into a session, and
        failures are throttled per address so the shared secret cannot be
        brute-forced through the form.
        """
        has_bearer = bool(self.extract_bearer())

        if has_bearer and self.authorize():
            return self._complete_login()

        if request.method == "GET":
            return render_template_string(
                LOGIN_PAGE,
                action=url_for("login"),
                error=None,
                csrf_field=CSRF_FIELD,
                csrf_token=self.sign_in_csrf(),
                next=self.safe_next(),
            ), 200

        if self.sign_in_throttled():
            log.warning("Sign-in throttled for %s",
                        self.client_ip() or "unknown")
            status = 429
            error = "Too many failed attempts. Try again later."
        elif not self.sign_in_csrf_ok(request.form.get(CSRF_FIELD)):
            log.warning("Sign-in rejected for %s: missing CSRF token",
                        self.client_ip() or "unknown")
            status = 400
            error = "Session expired. Reload the page and try again."
        elif any(self.token_matches(t) for t in self._presented_tokens()):
            return self._complete_login()
        else:
            self.note_failed_sign_in()
            status = 401
            error = "Invalid token."

        response = render_template_string(
            LOGIN_PAGE,
            action=url_for("login"),
            error=error,
            csrf_field=CSRF_FIELD,
            csrf_token=self.sign_in_csrf(),
            next=self.safe_next(),
        )
        return response, status

    def _complete_login(self):
        sid, _csrf = self.create_session()
        # Consumed by after_request, which sets the cookie on the response.
        request.environ["plc_new_session_id"] = sid
        log.info("Sign-in succeeded from %s", self.client_ip() or "unknown")
        return redirect(self.safe_next(), code=303)

    def logout(self):
        """Revoke the caller's session and drop the cookie."""
        sid = self.cookie_session_id()
        if self.destroy_session(sid):
            log.info("Session ended for %s", self.client_ip() or "unknown")
        request.environ["plc_clear_session_cookie"] = True
        return redirect(url_for("login"), code=303)

    # -- request classification -------------------------------------------

    def unauthenticated_ok(self, endpoint: str | None) -> bool:
        """Endpoints that must answer before a caller can authenticate."""
        return endpoint in PUBLIC_ENDPOINTS

    @staticmethod
    def is_state_change(method: str) -> bool:
        return method.upper() not in ("GET", "HEAD", "OPTIONS", "TRACE")


def install(app: Flask, config: SecurityConfig,
            now: Callable[[], float] | None = None) -> SecurityManager:
    """Attach authentication, sessions and CSRF to ``app``.

    After this call every request is authenticated except ``/login`` and the
    static files, and unsafe requests must prove they are not a cross-site
    forgery:

    * ``Authorization: Bearer <token>`` -- trusted as-is, no CSRF needed:
      nothing ambient is being abused.
    * session cookie + ``X-CSRF-Token`` -- the browser UI, where the CSRF token
      binds the request to a session that a third-party page cannot read.
    * no token configured on a loopback bind -- the local workflow, same-origin
      checked and with the ``Host`` header restricted to loopback.

    ``now`` is a clock injection point for tests; ``None`` selects the real
    clock (passing ``None`` through to ``SecurityManager`` would leave it with
    a non-callable ``_now`` and break sign-in with a TypeError).
    """
    manager = SecurityManager(config, now=now if now is not None else time.time)

    @app.before_request
    def _guard():
        if manager.unauthenticated_ok(request.endpoint):
            return None

        reason = None
        if not manager.host_header_allowed():
            reason = ("Host header does not name loopback while the dashboard "
                      "is unauthenticated")
        elif not manager.authorize():
            reason = ("no valid token (set DASHBOARD_AUTH_TOKEN to accept "
                      "remote clients)")
        else:
            # CSRF applies to credential-less *cookie* sessions: those are
            # ambient, so a third-party page could ride on them. A bearer
            # token is not ambient, and the no-token loopback workflow has no
            # session to bind a token to -- there the JSON content-type
            # requirement is what keeps cross-site POSTs out.
            #
            # The exemption is keyed on a *valid* bearer, not on the header's
            # presence: `Authorization: Bearer <garbage>` must not be able to
            # switch the CSRF check off for a cookie-borne session.
            session = manager.current_session()

            if (manager.is_state_change(request.method)
                    and not manager.has_valid_bearer()
                    and session is not None
                    and not manager.csrf_ok(session)):
                reason = (f"missing or invalid {CSRF_HEADER} for a "
                          "cookie-borne session")

        if reason is None:
            return None

        manager._log_denial(reason)

        # Navigable GETs are redirected to the sign-in page so a browser can
        # recover. A rejected *state change* is an error, never a redirect:
        # silently redirecting it would hide a failed logout or a forged
        # request behind a normal-looking 303.
        if request.path.startswith("/api/") or manager.is_state_change(request.method):
            return jsonify({"ok": False, "error": "authentication required"}), 401

        return redirect(url_for("login", next=_redirect_target()), code=303)

    @app.after_request
    def _session_cookies(response):
        sid = request.environ.pop("plc_new_session_id", None)
        if sid:
            response.set_cookie(
                SESSION_COOKIE_NAME, sid, **manager.session_cookie_kwargs()
            )
        if request.environ.pop("plc_clear_session_cookie", False):
            response.delete_cookie(
                SESSION_COOKIE_NAME, path=SESSION_COOKIE_PATH
            )
        # Never let a proxy or browser keep an authenticated response around.
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.add_url_rule("/login", endpoint="login", view_func=manager.login,
                     methods=["GET", "POST"])
    app.add_url_rule("/logout", endpoint="logout", view_func=manager.logout,
                     methods=["POST"])

    app.extensions["plc_security"] = manager

    log.info(
        "Control path authentication: %s",
        "token required" if manager.has_token
        else ("loopback-only, no token" if config.loopback_bind
              else "DISABLED (--insecure)"),
    )
    return manager


def _redirect_target() -> str:
    """Post-sign-in destination for the guard's redirect."""
    if request.method != "GET":
        return "/"
    target = request.full_path or "/"
    target = target.rstrip("?")
    if target.startswith("/") and not target.startswith("//"):
        return target
    return "/"


def config_from_env(environ=None) -> dict:
    """Read the ``DASHBOARD_*`` security settings from the environment."""
    env = environ if environ is not None else {}
    return {
        "token": env.get("DASHBOARD_AUTH_TOKEN") or None,
        "session_ttl": _coerce_ttl(
            env.get("DASHBOARD_SESSION_TTL", DEFAULT_SESSION_TTL)
        ),
        "cookie_secure": (env.get("DASHBOARD_COOKIE_SECURE", "auto") or "auto").lower(),
        "trust_proxy": _env_flag(env.get("DASHBOARD_TRUST_PROXY")),
        "trusted_proxies": _env_list(env.get("DASHBOARD_TRUSTED_PROXIES")),
        "insecure": _env_flag(env.get("DASHBOARD_INSECURE")),
    }


def _env_list(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    return tuple(part.strip() for part in str(value).split(",") if part.strip())


def _env_flag(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")
