"""Staff sign-in with Google (30 Nov 2026).

The owner's words: "there should be no key here. Anyone with a GreenBay email
should be able to log in directly." So the two staff pages
(/app/evaluations-ops.html and /app/partners-ops.html) show Google's "Sign in
with Google" button, and the routes behind them accept EITHER a staff session
OR the admin key. Machines (the deploy check, Pulse, curl) keep using keys.

How a sign-in works

  1. The browser gets a Google ID token from Google Identity Services.
  2. POST /tradein/staff/session sends it here. It is verified on the server
     with google-auth (signature against Google's keys, audience = our client
     ID, issuer, expiry). Then, from the VERIFIED claims only:
       - ``email_verified`` must be true;
       - the email's domain must be in STAFF_EMAIL_DOMAINS (greenbay.market);
       - ``hd``, the Google Workspace domain, must be present and equal to the
         email's domain (owner's decision of 3 Dec 2026: only GreenBay
         Workspace accounts). A personal Google account opened with a
         GreenBay address carries no ``hd`` and is refused. ``hd`` is never
         trusted on its own, and nothing is ever read from a token that has
         not been verified;
       - the token must be fresh (issued in the last ten minutes).
  3. The answer sets a cookie: the email and an expiry, signed with
     HMAC-SHA256 under a key derived from SECRET_KEY. HttpOnly, Secure,
     SameSite=Lax, 7 days (owner's decision of 3 Dec 2026; it was 30), with
     the ``__Host-`` prefix so no other site on greenbay.market can plant one.
     The signed token carries the same expiry, so a cookie kept past its
     max-age opens nothing.

What protects the cookie

  - No real secret, no sessions. SECRET_KEY must be set, at least 32
    characters, and not a value committed to this repository. Otherwise
    sign-in is refused (503), the pages fall back to the key prompt, and
    start-up logs why. There is no built-in default to fall back to.
  - A cookie is ambient: the browser sends it with requests other pages make.
    evaluate.greenbay.market and the storefront on greenbay.market are the
    same SITE, so SameSite alone does not separate them. Every request that is
    authenticated by the cookie must therefore come from this origin: a
    state-changing one must carry an Origin (or Referer) equal to our own, and
    a read is refused when the browser says it came from somewhere else. A
    request that presents the admin key is not affected.
  - Changing SECRET_KEY signs everyone out.

Settings (environment first, then the .env file):

    GOOGLE_OAUTH_CLIENT_ID   the OAuth client ID of type "Web application".
                             Empty (the default): Google sign-in is off and
                             the pages ask for the key, exactly as before.
    STAFF_EMAIL_DOMAINS      comma-separated, default "greenbay.market"
    SECRET_KEY               the signing secret (an existing setting)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from fastapi import Header, HTTPException, Query, Request
from loguru import logger

from greenbay_ai_evaluator.api import security

SESSION_COOKIE = "__Host-gb_staff"
SESSION_DAYS = 7
SESSION_MAX_AGE = SESSION_DAYS * 24 * 3600
DEFAULT_STAFF_DOMAINS = ("greenbay.market",)
MIN_SECRET_LENGTH = 32
# A Google ID token lives for an hour. Ours must have been issued just now, so
# one that leaks later cannot be traded for a session.
MAX_TOKEN_AGE_SECONDS = 600
CLOCK_SKEW_SECONDS = 60
GOOGLE_ISSUERS = frozenset({"accounts.google.com", "https://accounts.google.com"})

# Secret values that are public because they are committed to this repository
# (.env.example and the README). None of them can sign anything.
PUBLIC_SECRET_VALUES = frozenset({
    "change_this_to_a_random_secret_key",
    "change-me-to-a-long-random-secret",
    "your-secret-key", "your_secret_key", "secret", "changeme", "change-me",
})

NOT_SET_UP = "Google sign-in is not set up yet."
NOT_WORKSPACE = (
    "Sign in with your GreenBay Google Workspace account. "
    "This Google account is not part of GreenBay's Workspace."
)

# The two staff pages and the one Content-Security-Policy they are served
# with (app/main.py sets it as a header on these two paths). It is the pages'
# own policy (their <meta> tag says the same) plus what Google Identity
# Services needs, each limited to accounts.google.com/gsi/: the sign-in
# script, its stylesheet, its frames and its calls. Nothing else was widened,
# and no other site may frame these pages: they act with the signed-in
# person's session. nginx/nginx.conf sends the same policy for the same two
# paths: keep the three in step (tests/test_staff_sign_in.py checks them).
STAFF_PAGES = frozenset({"/app/evaluations-ops.html", "/app/partners-ops.html"})
STAFF_PAGE_CSP = (
    "default-src 'self'; "
    "script-src 'self' https://accounts.google.com/gsi/client; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://accounts.google.com/gsi/style; "
    "font-src https://fonts.gstatic.com; "
    "img-src 'self' data: https:; "
    "connect-src 'self' https://accounts.google.com/gsi/; "
    "frame-src https://accounts.google.com/gsi/; "
    "form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
)
_TOKEN_VERSION = "v1"
_KEY_CONTEXT = b"greenbay-staff-session-v1"
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class StaffAuthError(Exception):
    """A refused sign-in. ``status`` is the HTTP status to answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Staff:
    """Who is calling a staff route. ``email`` is set for a signed-in person
    and None for a caller that presented the admin key."""

    via: str                    # "session" | "key"
    email: str | None = None


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def _setting(name: str) -> str:
    """Environment first (present even when empty), then the app settings."""
    value = os.environ.get(name)
    if value is not None:
        return str(value).strip()
    try:
        from app.config import get_settings

        found = getattr(get_settings(), name.lower(), None)
        return "" if found is None else str(found).strip()
    except Exception:  # noqa: BLE001, a settings fault must not open or break a route
        return ""


def google_client_id() -> str:
    return _setting("GOOGLE_OAUTH_CLIENT_ID")


def allowed_domains() -> tuple[str, ...]:
    raw = _setting("STAFF_EMAIL_DOMAINS")
    domains = tuple(d.strip().lower().lstrip("@") for d in raw.split(",") if d.strip())
    return domains or DEFAULT_STAFF_DOMAINS


def session_secret_problem() -> str:
    """"" when SECRET_KEY can sign staff sessions, else why it cannot."""
    secret = _setting("SECRET_KEY")
    if not secret:
        return "SECRET_KEY is not set"
    if secret.lower() in PUBLIC_SECRET_VALUES or secret in security.PUBLIC_KEY_VALUES:
        return "SECRET_KEY is a value committed to the repository"
    if len(secret) < MIN_SECRET_LENGTH:
        return f"SECRET_KEY is shorter than {MIN_SECRET_LENGTH} characters"
    return ""


def sign_in_problem() -> str:
    """"" when Google sign-in can be used, else why it cannot (for the log and
    the operator; the public config route only says "not set up yet")."""
    if not google_client_id():
        return "GOOGLE_OAUTH_CLIENT_ID is not set"
    return session_secret_problem()


def sign_in_enabled() -> bool:
    return not sign_in_problem()


def log_sign_in_state() -> bool:
    """One start-up line saying whether staff can sign in with Google. Never
    logs a secret or a client ID."""
    problem = sign_in_problem()
    if not problem:
        logger.info(
            "[OK]   Staff sign-in: Google sign-in is on for "
            + ", ".join(allowed_domains())
        )
        return True
    if not google_client_id():
        logger.info("[OK]   Staff sign-in: Google sign-in is off (no client ID); the pages ask for the key")
    else:
        logger.error(
            f"[FAIL] Staff sign-in: {problem}. Google sign-in is refused until a private "
            f"SECRET_KEY of at least {MIN_SECRET_LENGTH} characters is set; the pages ask for the key."
        )
    return False


# ---------------------------------------------------------------------------
# The signed session
# ---------------------------------------------------------------------------
def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signing_key() -> bytes:
    """A key for this one purpose, derived from SECRET_KEY, so the secret
    itself never signs a cookie directly."""
    problem = session_secret_problem()
    if problem:
        raise StaffAuthError(503, NOT_SET_UP)
    return hmac.new(_setting("SECRET_KEY").encode("utf-8"), _KEY_CONTEXT, hashlib.sha256).digest()


def _signature(body: str) -> str:
    return _b64(hmac.new(_signing_key(), body.encode("ascii"), hashlib.sha256).digest())


def email_domain(email: str | None) -> str:
    text = str(email or "").strip().lower()
    return text.rsplit("@", 1)[1] if text.count("@") == 1 and not text.startswith("@") else ""


def domain_allowed(email: str | None) -> bool:
    domain = email_domain(email)
    return bool(domain) and domain in allowed_domains()


def sign_session(email: str, now: float | None = None) -> str:
    """The cookie value for *email*: ``v1.<payload>.<signature>``."""
    issued = int(now if now is not None else time.time())
    payload = {"e": email.strip().lower(), "iat": issued, "exp": issued + SESSION_MAX_AGE}
    body = f"{_TOKEN_VERSION}.{_b64(json.dumps(payload, separators=(',', ':')).encode('utf-8'))}"
    return f"{body}.{_signature(body)}"


def read_session(token: str | None, now: float | None = None) -> str | None:
    """The email a cookie value carries, or None when it is missing, tampered
    with, expired, from another secret, or for a domain no longer allowed.
    Never raises."""
    try:
        if not token or len(token) > 2048 or sign_in_problem():
            return None
        version, payload_b64, signature = token.split(".")
        if version != _TOKEN_VERSION:
            return None
        expected = _signature(f"{version}.{payload_b64}")
        if not hmac.compare_digest(signature.encode("ascii"), expected.encode("ascii")):
            return None
        payload = json.loads(_unb64(payload_b64))
        current = now if now is not None else time.time()
        if not isinstance(payload, dict) or float(payload.get("exp") or 0) <= current:
            return None
        if float(payload.get("iat") or 0) > current + CLOCK_SKEW_SECONDS:
            return None
        email = str(payload.get("e") or "").strip().lower()
        return email if domain_allowed(email) else None
    except Exception:  # noqa: BLE001, a bad cookie is simply not a session
        return None


# ---------------------------------------------------------------------------
# Google
# ---------------------------------------------------------------------------
def _google_verify(credential: str, client_id: str) -> dict[str, Any]:
    """Verify a Google ID token with google-auth and return its claims.

    ``verify_oauth2_token`` checks the signature against Google's published
    keys, the audience, the expiry and the issuer, and raises ValueError when
    any of them is wrong. Imported here so the module loads without the
    library (the test gate does not install it; the tests replace this
    function)."""
    from google.auth.transport import requests as google_requests
    from google.oauth2 import id_token

    return dict(id_token.verify_oauth2_token(
        credential, google_requests.Request(), audience=client_id,
        clock_skew_in_seconds=10,
    ))


def verify_google_credential(credential: str, now: float | None = None) -> str:
    """The staff email a Google ID token proves, or StaffAuthError.

    Everything is read from the claims google-auth returned AFTER verifying the
    token. The checks below repeat the audience and issuer on purpose: this
    function must stay safe if the verifier is ever swapped."""
    if not sign_in_enabled():
        raise StaffAuthError(503, NOT_SET_UP)
    client_id = google_client_id()
    credential = str(credential or "").strip()
    if not credential or len(credential) > 8192:
        raise StaffAuthError(401, "That sign-in did not work. Please try again.")
    try:
        claims = _google_verify(credential, client_id)
    except StaffAuthError:
        raise
    except Exception as e:  # noqa: BLE001, ValueError, a transport error, anything: not signed in
        logger.warning(f"Staff sign-in: Google token refused ({type(e).__name__})")
        raise StaffAuthError(401, "That sign-in did not work. Please try again.")

    current = now if now is not None else time.time()
    audience = claims.get("aud")
    audiences = audience if isinstance(audience, (list, tuple)) else [audience]
    if client_id not in audiences or len(audiences) != 1:
        logger.warning("Staff sign-in: token was issued for another app")
        raise StaffAuthError(401, "That sign-in did not work. Please try again.")
    if claims.get("iss") not in GOOGLE_ISSUERS:
        logger.warning("Staff sign-in: token is not from Google")
        raise StaffAuthError(401, "That sign-in did not work. Please try again.")
    try:
        issued = float(claims.get("iat") or 0)
        expires = float(claims.get("exp") or 0)
    except (TypeError, ValueError):
        issued = expires = 0.0
    if expires <= current or issued <= 0 or current - issued > MAX_TOKEN_AGE_SECONDS + CLOCK_SKEW_SECONDS:
        raise StaffAuthError(401, "That sign-in has expired. Please sign in again.")

    email = str(claims.get("email") or "").strip().lower()
    # Google sends a real boolean; a string "true" from anything else is not trusted.
    if claims.get("email_verified") is not True:
        logger.warning("Staff sign-in: refused, the email is not verified by Google")
        raise StaffAuthError(403, "Google has not verified that email address, so we cannot sign you in.")
    domain = email_domain(email)
    hosted = str(claims.get("hd") or "").strip().lower()
    if not domain or domain not in allowed_domains() or (hosted and hosted != domain):
        logger.warning(f"Staff sign-in: refused, {domain or 'no domain'} is not a staff domain")
        raise StaffAuthError(
            403, "Use your GreenBay email to sign in. That account is not a GreenBay account.")
    if not hosted:
        # A verified GreenBay address on a personal Google account: not ours.
        logger.warning(f"Staff sign-in: refused, {domain} account is not in a Google Workspace")
        raise StaffAuthError(403, NOT_WORKSPACE)
    return email


# ---------------------------------------------------------------------------
# Same-origin check for requests authenticated by the cookie
# ---------------------------------------------------------------------------
def _host(request: Request) -> str:
    return str(request.headers.get("host") or "").strip().lower()


def _same_host(url: str | None, request: Request) -> bool:
    try:
        netloc = urlsplit(str(url or "")).netloc.strip().lower()
    except ValueError:
        return False
    return bool(netloc) and netloc == _host(request)


def cross_site_problem(request: Request) -> str:
    """"" when a cookie-authenticated request may be honoured, else why not.

    State-changing methods must prove they come from this origin: an Origin
    header equal to our own host, or failing that the browser's own
    Sec-Fetch-Site: same-origin, or a Referer on our host. A read is refused
    when the browser says it came from another origin (an Origin header that
    is not ours, or Sec-Fetch-Site other than same-origin or a typed address).
    """
    origin = request.headers.get("origin")
    fetch_site = str(request.headers.get("sec-fetch-site") or "").strip().lower()
    unsafe = request.method.upper() in _UNSAFE_METHODS
    if origin is not None:
        return "" if _same_host(origin, request) else "the request came from another site"
    if fetch_site:
        if fetch_site == "same-origin" or (fetch_site == "none" and not unsafe):
            return ""
        return "the request came from another site"
    if not unsafe:
        return ""
    referer = request.headers.get("referer")
    if referer and _same_host(referer, request):
        return ""
    return "the request does not say which site it came from"


def require_same_origin(request: Request) -> None:
    problem = cross_site_problem(request)
    if problem:
        logger.warning(f"Staff session: {request.method} {request.url.path} refused, {problem}")
        raise HTTPException(status_code=403, detail="This request did not come from the GreenBay staff page.")


# ---------------------------------------------------------------------------
# FastAPI dependencies
# ---------------------------------------------------------------------------
def session_email(request: Request) -> str | None:
    """The signed-in staff email on this request, or None."""
    return read_session(request.cookies.get(SESSION_COOKIE))


def verify_staff(
    request: Request,
    key: str = Query("", alias="key", max_length=200),
    x_admin_key: str = Header("", alias="X-Admin-Key"),
) -> Staff:
    """Gate for the staff pages' routes: the admin key OR a staff session.

    A request that presents a key is judged on the key alone, exactly as
    ``verify_admin_key`` judges it (403 for a wrong key, 503 while the key is
    unset or public). Otherwise a valid session cookie from this origin signs
    the caller in. With neither, the answer is what it always was.
    """
    if (x_admin_key or key or "").strip():
        security.verify_admin_key(key=key, x_admin_key=x_admin_key)
        return Staff(via="key")
    email = session_email(request)
    if email:
        require_same_origin(request)
        return Staff(via="session", email=email)
    security.verify_admin_key(key="", x_admin_key="")   # raises 503 or 403, as before
    raise HTTPException(status_code=403, detail="forbidden")  # pragma: no cover


def staff_or_none(
    request: Request,
    key: str = Query("", alias="key", max_length=200),
    x_admin_key: str = Header("", alias="X-Admin-Key"),
) -> Staff | None:
    """The caller's staff identity without raising, for a public route that
    shows staff more than it shows everyone else."""
    try:
        return verify_staff(request, key=key, x_admin_key=x_admin_key)
    except HTTPException:
        return None


def operator(staff: Staff | Any, typed: str | None, field: str = "actor") -> str:
    """The name stored with a staff action.

    A signed-in person is recorded by their own email, whatever the page sent,
    so nobody types a name and nobody can act under someone else's. A caller
    with the admin key (a machine, or a page in key mode) must still say who
    is acting.
    """
    email = getattr(staff, "email", None)
    if email:
        return email
    name = str(typed or "").strip()
    if len(name) < 2:
        raise HTTPException(
            status_code=422,
            detail=f"{field}: say who is doing this. It is required when the admin key is used.",
        )
    return name[:100]
