"""Staff sign in with Google (30 Nov 2026).

The owner: "there should be no key here. Anyone with a GreenBay email should
be able to log in directly."

What this locks down:

1. A Google ID token is verified on the server and only then believed: the
   audience, the issuer, a verified email, a staff domain, a fresh token.
   The ``hd`` claim is never trusted on its own, and since 3 Dec 2026 it
   must be there: only GreenBay Workspace accounts sign in.
2. The session cookie: signed, HttpOnly, Secure, SameSite=Lax, 7 days (30
   until 3 Dec 2026), in the cookie and in the signed token alike. An
   expired or tampered cookie, or one signed with another secret, is nobody.
3. No real secret, no sessions.
4. A cookie is ambient, so a request it authenticates must come from our own
   origin. The admin key path is not affected.
5. Every staff route takes a session OR the admin key; the read-only key and
   the maintenance routes are unchanged.
6. A signed-in person's actions are stored under their own email.
7. The pages, their Content-Security-Policy, nginx, the deploy workflow.

Google itself is never called: the one function that talks to it
(staff_auth._google_verify) is replaced. Offline and deterministic.
"""

from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import greenbay_ai_evaluator.api.router as router
from greenbay_ai_evaluator.api import listing_router, outcome_router, security, staff_auth, staff_router
from greenbay_ai_evaluator.models.listing_models import ListingRequest
from greenbay_ai_evaluator.models.outcome_models import EvaluationOutcome, OfferEvent
from greenbay_ai_evaluator.models.partner_models import PartnerQrCode
from greenbay_ai_evaluator.partners import data_api
from greenbay_ai_evaluator.tests.test_markets import _req, calls, db  # noqa: F401 (fixtures)
from greenbay_ai_evaluator.tests.test_partners import kenya  # noqa: F401 (fixture)

BACKEND = Path(__file__).resolve().parents[2]
REPO = BACKEND.parent
FRONTEND = BACKEND / "frontend"

ADMIN_KEY = "an-admin-key-used-only-in-these-tests"
READONLY_KEY = "a-read-only-key-used-only-in-these-tests"
SECRET = "s3ss10n-signing-secret-for-these-tests-only-0123456789"
CLIENT_ID = "1234567890-testclientid.apps.googleusercontent.com"
ORIGIN = "https://testserver"
STAFF = "achieng@greenbay.market"
COOKIE = staff_auth.SESSION_COOKIE
EM_DASH = "—"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
def _claims(**over) -> dict:
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com", "aud": CLIENT_ID, "azp": CLIENT_ID,
        "sub": "110169484474386276334", "email": STAFF, "email_verified": True,
        "hd": "greenbay.market", "name": "Achieng Otieno", "iat": now - 5, "exp": now + 3595,
    }
    claims.update(over)
    return {k: v for k, v in claims.items() if v is not None}


@pytest.fixture
def google(monkeypatch):
    """Google's verdict on the token, scripted. ``box['claims']`` is what the
    verifier returns; ``box['error']`` makes it refuse the token instead."""
    box: dict = {"claims": _claims(), "error": None, "calls": []}

    def verify(credential, client_id):
        box["calls"].append((credential, client_id))
        if box["error"] is not None:
            raise box["error"]
        return dict(box["claims"])

    monkeypatch.setattr(staff_auth, "_google_verify", verify)
    return box


@pytest.fixture
def signed_in_env(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", SECRET)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("STAFF_EMAIL_DOMAINS", "greenbay.market")
    monkeypatch.setenv("DASHBOARD_KEY", ADMIN_KEY)
    monkeypatch.setenv("READONLY_DASHBOARD_KEY", READONLY_KEY)
    monkeypatch.delenv("ALLOW_DEFAULT_DASHBOARD_KEY", raising=False)


def _app(db):  # noqa: F811
    from app.database.db import get_db

    app = FastAPI()
    app.include_router(staff_router.staff_router, prefix="/tradein")
    app.include_router(data_api.partner_admin_router, prefix="/tradein")
    app.include_router(data_api.partner_portal_router, prefix="/tradein")
    app.include_router(listing_router.listing_router, prefix="/tradein")
    app.include_router(outcome_router.outcome_admin_router, prefix="/tradein")
    app.include_router(router.evaluator_router, prefix="/tradein")
    app.dependency_overrides[get_db] = lambda: db
    return app


@pytest.fixture
def client(db, kenya, signed_in_env, google):  # noqa: F811
    """Nobody signed in. https, so the Secure cookie is sent back."""
    c = TestClient(_app(db), base_url=ORIGIN)
    c.admin = {"X-Admin-Key": ADMIN_KEY}
    c.origin = {"Origin": ORIGIN}
    return c


def _sign_in(c, credential="a-google-id-token-from-the-browser", **headers):
    return c.post("/tradein/staff/session", json={"credential": credential},
                  headers={"Origin": ORIGIN, **headers})


@pytest.fixture
def staff(client):
    """The same client, signed in as a GreenBay person."""
    r = _sign_in(client)
    assert r.status_code == 200, r.text
    return client


def _evaluation(db) -> str:  # noqa: F811
    return router.evaluate_trade_in(_req("KE"), db).session_id


def _cookie_header(r) -> str:
    return r.headers.get("set-cookie", "")


# ---------------------------------------------------------------------------
# 1. the Google token
# ---------------------------------------------------------------------------
class TestGoogleToken:
    def test_a_greenbay_person_signs_in(self, client, google):
        r = _sign_in(client)
        assert r.status_code == 200
        assert r.json()["email"] == STAFF and r.json()["via"] == "session" and r.json()["signed_in"] is True
        # verified on the server, against OUR client ID
        assert google["calls"] == [("a-google-id-token-from-the-browser", CLIENT_ID)]
        assert client.get("/tradein/staff/me").json() == {"signed_in": True, "via": "session", "email": STAFF}

    def test_the_cookie_is_signed_httponly_secure_lax_for_7_days(self, client):
        header = _cookie_header(_sign_in(client))
        assert header.startswith(f"{COOKIE}=v1.")
        flags = [p.strip().lower() for p in header.split(";")[1:]]
        assert "httponly" in flags and "secure" in flags and "samesite=lax" in flags and "path=/" in flags
        assert f"max-age={7 * 24 * 3600}" in flags
        assert not any(f.startswith("domain=") for f in flags)   # host-only, as __Host- requires
        assert COOKIE.startswith("__Host-")
        # The email is in the cookie in the clear, and the secret is nowhere in it.
        value = header.split(";")[0].split("=", 1)[1]
        assert SECRET not in value and ADMIN_KEY not in value
        payload = json.loads(base64.urlsafe_b64decode(value.split(".")[1] + "=="))
        assert payload["e"] == STAFF and payload["exp"] - payload["iat"] == 7 * 24 * 3600

    def test_wrong_audience_is_refused_by_the_verifier(self, client, google):
        # google-auth raises ValueError when the token was issued for another app.
        google["error"] = ValueError("Token has wrong audience other-app, expected one of [...]")
        r = _sign_in(client)
        assert r.status_code == 401 and COOKIE not in _cookie_header(r)
        assert client.get("/tradein/staff/me").status_code == 401

    def test_wrong_audience_is_refused_even_if_the_verifier_let_it_through(self, client, google):
        for aud in ("another-app.apps.googleusercontent.com", [CLIENT_ID, "another-app"], "", None):
            google["claims"] = _claims(aud=aud)
            r = _sign_in(client)
            assert r.status_code == 401 and COOKIE not in _cookie_header(r), aud

    @pytest.mark.parametrize("verified", [False, "true", "True", 1, None])
    def test_an_unverified_email_is_refused(self, client, google, verified):
        google["claims"] = _claims(email_verified=verified)
        r = _sign_in(client)
        assert r.status_code == 403 and COOKIE not in _cookie_header(r)
        assert "not verified" in r.json()["detail"] and EM_DASH not in r.json()["detail"]

    @pytest.mark.parametrize("email,hd", [
        ("someone@gmail.com", None),
        ("someone@gmail.com", "greenbay.market"),            # hd alone is never trusted
        ("someone@evil.example", "greenbay.market"),
        ("achieng@greenbay.market.evil.example", None),      # a lookalike
        ("achieng@notgreenbay.market", None),
        ("greenbay.market@evil.example", None),
        ("achieng@greenbay.market", "another-company.com"),  # hd disagrees with the email
        ("achieng@GREENBAY.MARKET@evil.example", None),
        ("", "greenbay.market"),
        ("greenbay.market", "greenbay.market"),
    ])
    def test_a_non_greenbay_account_is_refused(self, client, google, email, hd):
        google["claims"] = _claims(email=email, hd=hd)
        r = _sign_in(client)
        assert r.status_code == 403 and COOKIE not in _cookie_header(r), (email, hd)
        assert "GreenBay email" in r.json()["detail"]
        assert client.get("/tradein/admin/outcomes/queue").status_code == 403

    @pytest.mark.parametrize("hd", [None, ""])
    def test_a_greenbay_email_without_a_workspace_claim_is_refused(self, client, google, hd):
        # Owner's decision of 3 Dec 2026: only GreenBay Workspace accounts. A
        # personal Google account opened with a GreenBay address is verified
        # by Google but has no hd.
        google["claims"] = _claims(hd=hd)
        r = _sign_in(client)
        assert r.status_code == 403 and COOKIE not in _cookie_header(r)
        detail = r.json()["detail"]
        assert detail == staff_auth.NOT_WORKSPACE and "Workspace" in detail and EM_DASH not in detail
        assert client.get("/tradein/staff/me").status_code == 401

    def test_a_workspace_account_on_a_staff_domain_signs_in(self, client, google):
        google["claims"] = _claims(hd="greenbay.market")
        assert _sign_in(client).status_code == 200
        # hd must equal the email's domain, and both must be staff domains
        google["claims"] = _claims(hd="GreenBay.Market")
        assert _sign_in(client).status_code == 200

    def test_case_does_not_matter_and_more_domains_can_be_allowed(self, client, google, monkeypatch):
        google["claims"] = _claims(email="Achieng@GreenBay.Market", hd="greenbay.market")
        assert _sign_in(client).json()["email"] == STAFF
        google["claims"] = _claims(email="sunday@greenbay.ng", hd="greenbay.ng")
        assert _sign_in(client).status_code == 403
        monkeypatch.setenv("STAFF_EMAIL_DOMAINS", "greenbay.market, @greenbay.ng")
        assert _sign_in(client).json()["email"] == "sunday@greenbay.ng"

    def test_a_token_that_is_not_fresh_is_refused(self, client, google):
        now = int(time.time())
        for iat, exp in ((now - 3000, now + 600),      # issued 50 minutes ago: could be a replay
                         (now - 7200, now - 3600),     # expired
                         (0, now + 600), (None, None)):
            google["claims"] = _claims(iat=iat, exp=exp)
            r = _sign_in(client)
            assert r.status_code == 401 and COOKIE not in _cookie_header(r), (iat, exp)

    def test_a_token_not_from_google_is_refused(self, client, google):
        google["claims"] = _claims(iss="https://accounts.evil.example")
        assert _sign_in(client).status_code == 401

    def test_any_verifier_failure_is_a_refusal_not_an_error(self, client, google):
        for error in (ValueError("Token expired"), RuntimeError("could not fetch Google's keys"), KeyError("kid")):
            google["error"] = error
            r = _sign_in(client)
            assert r.status_code == 401 and "try again" in r.json()["detail"]
            assert "Token expired" not in r.text and "kid" not in r.text   # nothing from inside is echoed

    def test_a_missing_or_junk_credential_is_refused(self, client):
        assert client.post("/tradein/staff/session", json={}, headers=client.origin).status_code == 422
        assert client.post("/tradein/staff/session", json={"credential": "x"}, headers=client.origin).status_code == 422
        assert client.post("/tradein/staff/session", json={"credential": "x" * 9000},
                           headers=client.origin).status_code == 422

    def test_the_real_verifier_asks_google_auth_for_our_audience(self, monkeypatch):
        id_token = pytest.importorskip("google.oauth2.id_token")
        pytest.importorskip("google.auth.transport.requests")
        seen = {}

        def fake(token, request, audience=None, clock_skew_in_seconds=0):
            seen.update(token=token, audience=audience, request=type(request).__name__)
            return {"aud": audience, "email": STAFF}

        monkeypatch.setattr(id_token, "verify_oauth2_token", fake)
        assert staff_auth._google_verify("the-token", CLIENT_ID)["email"] == STAFF
        assert seen["token"] == "the-token" and seen["audience"] == CLIENT_ID and seen["request"] == "Request"

    def test_google_auth_is_a_listed_requirement(self):
        reqs = (BACKEND / "requirements.txt").read_text(encoding="utf-8")
        assert re.search(r"^google-auth\b", reqs, re.M)

    def test_nothing_is_read_from_an_unverified_token(self):
        import inspect

        src = inspect.getsource(staff_auth)
        # The Google token is never opened by hand: its claims come from
        # google-auth's verifier and from nowhere else.
        assert src.count("id_token.verify_oauth2_token(") == 1
        for by_hand in ("import jwt", "jwt.", "get_unverified", "verify=False", "verify_signature",
                        "credential.split(", "_unb64(credential"):
            assert by_hand not in src, by_hand
        verify = inspect.getsource(staff_auth.verify_google_credential)
        assert verify.index("_google_verify(credential, client_id)") < verify.index('claims.get("email")')


# ---------------------------------------------------------------------------
# 2. the session cookie
# ---------------------------------------------------------------------------
class TestSessionCookie:
    def test_round_trip(self, signed_in_env):
        token = staff_auth.sign_session(STAFF)
        assert staff_auth.read_session(token) == STAFF

    def test_it_lasts_7_days_and_not_a_second_more(self, signed_in_env):
        assert staff_auth.SESSION_DAYS == 7 and staff_auth.SESSION_MAX_AGE == 7 * 24 * 3600
        start = 1_800_000_000
        token = staff_auth.sign_session(STAFF, now=start)
        assert staff_auth.read_session(token, now=start + 7 * 24 * 3600 - 1) == STAFF
        assert staff_auth.read_session(token, now=start + 7 * 24 * 3600) is None
        assert staff_auth.read_session(token, now=start + 8 * 24 * 3600) is None
        assert staff_auth.read_session(token, now=start + 29 * 24 * 3600) is None   # was still valid at 30 days

    def test_an_expired_cookie_opens_nothing(self, client, signed_in_env):
        old = staff_auth.sign_session(STAFF, now=time.time() - 8 * 24 * 3600)
        client.cookies.set(COOKIE, old)
        assert client.get("/tradein/staff/me").status_code == 401
        assert client.get("/tradein/admin/outcomes/queue").status_code == 403

    def test_a_tampered_cookie_opens_nothing(self, client, signed_in_env):
        good = staff_auth.sign_session(STAFF)
        version, payload, signature = good.split(".")
        forged_payload = base64.urlsafe_b64encode(json.dumps(
            {"e": "boss@greenbay.market", "iat": int(time.time()), "exp": int(time.time()) + 10 ** 9},
            separators=(",", ":")).encode()).rstrip(b"=").decode()
        bad = [
            f"{version}.{forged_payload}.{signature}",            # another email, the old signature
            f"{version}.{payload}.{signature[:-2]}AA",            # a changed signature
            f"{version}.{payload}.",                               # no signature
            f"{version}.{payload}",                                # two parts
            f"v2.{payload}.{signature}",                           # another version
            f"{version}.{payload}.{signature}.extra",
            "", "null", "v1..", "a.b.c", "x" * 5000,
            base64.urlsafe_b64encode(b'{"e":"boss@greenbay.market"}').decode(),
        ]
        for token in bad:
            assert staff_auth.read_session(token) is None, token[:40]
            client.cookies.set(COOKIE, token)
            assert client.get("/tradein/staff/me").status_code == 401, token[:40]
            assert client.get("/tradein/admin/outcomes/queue").status_code == 403, token[:40]
        assert staff_auth.read_session(good) == STAFF   # and the real one still works

    def test_a_cookie_signed_with_another_secret_opens_nothing(self, monkeypatch, signed_in_env):
        token = staff_auth.sign_session(STAFF)
        monkeypatch.setenv("SECRET_KEY", "a-different-signing-secret-of-enough-length-000000")
        assert staff_auth.read_session(token) is None   # changing the secret signs everyone out

    def test_a_cookie_for_a_domain_that_is_no_longer_allowed_opens_nothing(self, monkeypatch, signed_in_env):
        token = staff_auth.sign_session(STAFF)
        monkeypatch.setenv("STAFF_EMAIL_DOMAINS", "another-company.com")
        assert staff_auth.read_session(token) is None

    def test_the_secret_does_not_sign_directly(self, signed_in_env):
        import hashlib
        import hmac

        token = staff_auth.sign_session(STAFF, now=1_800_000_000)
        body, signature = token.rsplit(".", 1)
        raw = base64.urlsafe_b64encode(
            hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
        assert signature != raw   # a key derived for this one purpose signed it

    def test_sign_out_clears_the_cookie(self, staff):
        assert staff.get("/tradein/admin/outcomes/queue").status_code == 200
        r = staff.post("/tradein/staff/sign-out", headers=staff.origin)
        assert r.status_code == 200 and r.json() == {"signed_in": False}
        header = _cookie_header(r).lower()
        assert header.startswith(f"{COOKIE.lower()}=") and ("max-age=0" in header or "expires=" in header)
        assert staff.get("/tradein/staff/me").status_code == 401
        assert staff.get("/tradein/admin/outcomes/queue").status_code == 403
        assert staff.post("/tradein/staff/sign-out", headers=staff.origin).status_code == 200   # twice is fine


# ---------------------------------------------------------------------------
# 3. no real secret, no sessions
# ---------------------------------------------------------------------------
class TestSecretIsRequired:
    @pytest.mark.parametrize("secret", [
        None, "", "   ", "short-secret", "change_this_to_a_random_secret_key", "CHANGE_THIS_TO_A_RANDOM_SECRET_KEY",
        "change-me-to-a-long-random-secret", "greenbay-admin-2026", "x" * 31,
    ])
    def test_sign_in_is_refused_without_a_real_secret(self, client, monkeypatch, secret):
        good_cookie = staff_auth.sign_session(STAFF)
        if secret is None:
            monkeypatch.delenv("SECRET_KEY", raising=False)
            from app.config import get_settings
            monkeypatch.setattr(get_settings(), "secret_key", "")
        else:
            monkeypatch.setenv("SECRET_KEY", secret)
        assert staff_auth.session_secret_problem() and not staff_auth.sign_in_enabled()
        cfg = client.get("/tradein/staff/config").json()
        assert cfg["google_sign_in"] is False and cfg["google_client_id"] == ""
        assert cfg["message"] == "Google sign-in is not set up yet."
        r = _sign_in(client)
        assert r.status_code == 503 and COOKIE not in _cookie_header(r)
        with pytest.raises(staff_auth.StaffAuthError):
            staff_auth.sign_session(STAFF)
        # A cookie from when there was a secret is worth nothing now.
        client.cookies.set(COOKIE, good_cookie)
        assert client.get("/tradein/admin/outcomes/queue").status_code == 403
        # The key path is untouched.
        assert client.get("/tradein/admin/outcomes/queue", headers=client.admin).status_code == 200

    def test_there_is_no_built_in_default(self):
        from app.config import Settings

        assert Settings.model_fields["secret_key"].default == ""
        assert Settings.model_fields["google_oauth_client_id"].default == ""
        assert Settings.model_fields["staff_email_domains"].default == "greenbay.market"
        assert staff_auth.MIN_SECRET_LENGTH >= 32

    def test_no_client_id_means_the_key_prompt_as_before(self, client, monkeypatch):
        monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "")
        cfg = client.get("/tradein/staff/config").json()
        assert cfg == {"google_sign_in": False, "google_client_id": "", "domains": ["greenbay.market"],
                       "message": "Google sign-in is not set up yet.", "session_days": 7}
        assert _sign_in(client).status_code == 503

    def test_the_config_route_gives_the_client_id_and_no_secret(self, client):
        r = client.get("/tradein/staff/config")
        assert r.json()["google_sign_in"] is True and r.json()["google_client_id"] == CLIENT_ID
        assert r.headers["cache-control"] == "no-store"
        assert SECRET not in r.text and ADMIN_KEY not in r.text

    def test_start_up_says_which_and_never_logs_a_value(self, signed_in_env, monkeypatch):
        from loguru import logger

        lines: list[str] = []
        sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
        try:
            assert staff_auth.log_sign_in_state() is True
            monkeypatch.setenv("SECRET_KEY", "short")
            assert staff_auth.log_sign_in_state() is False
            monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "")
            assert staff_auth.log_sign_in_state() is False
        finally:
            logger.remove(sink)
        text = "\n".join(lines)
        assert "Google sign-in is on" in text and "SECRET_KEY is shorter than 32" in text and "is off" in text
        assert SECRET not in text and CLIENT_ID not in text and "short\n" not in text.replace("shorter", "")


# ---------------------------------------------------------------------------
# 4. the cookie only works from our own page
# ---------------------------------------------------------------------------
class TestCrossSiteRequests:
    def test_a_cross_site_post_with_the_cookie_is_refused_and_writes_nothing(self, staff, db):  # noqa: F811
        sid = _evaluation(db)
        path = f"/tradein/admin/outcomes/{sid}/team-price"
        for headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "https://greenbay.market"},              # the same SITE, another origin
            {"Origin": "https://www.greenbay.market"},
            {"Origin": "https://testserver.evil.example"},
            {"Origin": "https://testserver:8443"},              # another port is another origin
            {"Origin": "null"},
            {"Origin": ""},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},
            {"Sec-Fetch-Site": "none"},                          # a typed address cannot POST
            {"Referer": "https://evil.example/page"},
            {},                                                  # says nothing about where it came from
        ):
            r = staff.post(path, json={"price": 9000}, headers=headers)
            assert r.status_code == 403, headers
            assert "staff page" in r.json()["detail"]
        db.expire_all()
        assert db.query(EvaluationOutcome).filter_by(valuation_session_id=sid).one().team_price is None
        assert db.query(OfferEvent).filter_by(event_type="team_price").count() == 0

    def test_the_same_post_from_our_own_page_works(self, staff, db):  # noqa: F811
        sid = _evaluation(db)
        path = f"/tradein/admin/outcomes/{sid}/team-price"
        assert staff.post(path, json={"price": 9000}, headers={"Origin": ORIGIN}).status_code == 200
        assert staff.post(path, json={"price": 9100}, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
        assert staff.post(path, json={"price": 9200},
                          headers={"Referer": f"{ORIGIN}/app/evaluations-ops.html"}).status_code == 200

    def test_another_origin_cannot_read_staff_data_with_the_cookie(self, staff):
        path = "/tradein/admin/outcomes/queue"
        assert staff.get(path).status_code == 200                                   # our page: no Origin on a GET
        assert staff.get(path, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
        assert staff.get(path, headers={"Sec-Fetch-Site": "none"}).status_code == 200   # typed into the address bar
        for headers in ({"Origin": "https://greenbay.market"}, {"Origin": "https://evil.example"},
                        {"Sec-Fetch-Site": "same-site"}, {"Sec-Fetch-Site": "cross-site"}):
            assert staff.get(path, headers=headers).status_code == 403, headers
            assert staff.get("/tradein/staff/me", headers=headers).status_code == 401, headers

    def test_sign_in_and_sign_out_cannot_be_started_from_another_site(self, client, staff):
        for origin in ("https://evil.example", "https://greenbay.market"):
            r = client.post("/tradein/staff/session", json={"credential": "a-google-id-token-from-the-browser"},
                            headers={"Origin": origin})
            assert r.status_code == 403 and COOKIE not in _cookie_header(r)
            assert staff.post("/tradein/staff/sign-out", headers={"Origin": origin}).status_code == 403
        assert staff.get("/tradein/staff/me").status_code == 200   # still signed in

    def test_the_key_path_needs_no_origin_and_ignores_one(self, client, db):  # noqa: F811
        sid = _evaluation(db)
        path = f"/tradein/admin/outcomes/{sid}/team-price"
        body = {"actor": "Deploy check", "price": 9000}
        assert client.post(path, json=body, headers=client.admin).status_code == 200            # a machine: no Origin
        assert client.post(path, json=body, headers={**client.admin, "Origin": "https://pulse.example"}).status_code == 200

    def test_same_site_is_not_treated_as_same_origin_anywhere_in_the_rule(self):
        import inspect

        src = inspect.getsource(staff_auth.cross_site_problem)
        assert '"same-origin"' in src and '"same-site"' not in src


# ---------------------------------------------------------------------------
# 5. every staff route takes a session OR the key
# ---------------------------------------------------------------------------
class TestSessionOrKey:
    def test_the_three_staff_routers_are_gated_by_verify_staff(self):
        gated = (
            [r for r in outcome_router.outcome_admin_router.routes]
            + [r for r in data_api.partner_admin_router.routes]
            + [r for r in listing_router.listing_router.routes if "/admin/" in r.path]
        )
        assert len(gated) >= 25
        for route in gated:
            calls_ = [d.call for d in route.dependant.dependencies]
            assert staff_auth.verify_staff in calls_, route.path
            assert security.verify_admin_key not in calls_ and security.verify_readonly_or_admin_key not in calls_

    def test_a_session_opens_every_staff_read(self, staff, db):  # noqa: F811
        sid = _evaluation(db)
        for path in ("/tradein/admin/outcomes/queue", "/tradein/admin/outcomes/summary",
                     f"/tradein/admin/outcomes/{sid}", "/tradein/admin/listing-requests",
                     "/tradein/admin/listing-requests/due", "/tradein/partners/admin/overview",
                     "/tradein/partners/admin/credits", "/tradein/partners/admin/partners",
                     "/tradein/partners/admin/review-leads"):
            assert staff.get(path).status_code == 200, path

    def test_nobody_signed_in_and_no_key_is_refused_as_before(self, client, db):  # noqa: F811
        sid = _evaluation(db)
        for path in ("/tradein/admin/outcomes/queue", "/tradein/admin/listing-requests",
                     "/tradein/partners/admin/overview"):
            assert client.get(path).status_code == 403, path
        assert client.post(f"/tradein/admin/outcomes/{sid}/team-price", json={"actor": "X Y", "price": 1},
                           headers=client.origin).status_code == 403

    def test_the_admin_key_still_works_everywhere(self, client, db):  # noqa: F811
        sid = _evaluation(db)
        for path in ("/tradein/admin/outcomes/queue", f"/tradein/admin/outcomes/{sid}",
                     "/tradein/admin/listing-requests/due", "/tradein/partners/admin/overview"):
            assert client.get(path, headers=client.admin).status_code == 200, path
            assert client.get(path, headers={"X-Admin-Key": "wrong"}).status_code == 403, path
            assert client.get(path, headers={"X-Admin-Key": READONLY_KEY}).status_code == 403, path
        assert client.get("/tradein/staff/me", headers=client.admin).json() == {
            "signed_in": True, "via": "key", "email": None}
        assert client.get("/tradein/staff/me", headers={"X-Admin-Key": "wrong"}).status_code == 401

    def test_a_presented_key_is_judged_on_the_key_alone(self, staff):
        # A wrong key is a wrong key, even from a signed-in browser.
        assert staff.get("/tradein/admin/outcomes/queue", headers={"X-Admin-Key": "wrong"}).status_code == 403
        assert staff.get("/tradein/admin/outcomes/queue", headers={"X-Admin-Key": ADMIN_KEY}).status_code == 200

    def test_a_public_admin_key_still_opens_nothing_but_a_session_still_works(self, staff, monkeypatch):
        monkeypatch.setenv("DASHBOARD_KEY", "greenbay-admin-2026")
        assert staff.get("/tradein/admin/outcomes/queue",
                         headers={"X-Admin-Key": "greenbay-admin-2026"}).status_code == 503
        assert staff.get("/tradein/admin/outcomes/queue").status_code == 200

    def test_the_maintenance_routes_stay_key_only(self, staff):
        # Deleting, purging and backfilling are not what a staff sign-in is for.
        from greenbay_ai_evaluator.api.router import evaluator_router

        key_only = [r for r in evaluator_router.routes
                    if security.verify_admin_key in [d.call for d in r.dependant.dependencies]]
        assert len(key_only) >= 14
        for route in key_only:
            assert staff_auth.verify_staff not in [d.call for d in route.dependant.dependencies], route.path
        assert staff.post("/tradein/admin/purge-test-records?dry_run=true", headers=staff.origin).status_code == 403
        assert staff.post("/tradein/admin/delete-eval-record?ref=abc12345", headers=staff.origin).status_code == 403
        assert staff.get("/tradein/pickup-requests").status_code == 403

    def test_the_read_only_routes_do_not_take_a_session(self, staff):
        assert staff.get("/tradein/partners/mika/portal/summary").status_code == 403
        assert staff.get("/tradein/partners/mika/portal/summary",
                         headers={"X-Admin-Key": READONLY_KEY}).status_code == 200

    def test_staff_read_the_whole_evaluation_a_customer_does_not(self, staff, client, db):  # noqa: F811
        sid = router.evaluate_trade_in(_req("KE", age_years=7), db).session_id   # a person decides
        assert staff.get(f"/tradein/{sid}").json()["opening_offer"] > 0
        staff.post("/tradein/staff/sign-out", headers=staff.origin)
        assert staff.get(f"/tradein/{sid}").json()["opening_offer"] is None


# ---------------------------------------------------------------------------
# 6. the operator's name comes from the session
# ---------------------------------------------------------------------------
class TestOperatorName:
    def test_a_signed_in_persons_action_is_stored_under_their_email(self, staff, db):  # noqa: F811
        sid = _evaluation(db)
        r = staff.post(f"/tradein/admin/outcomes/{sid}/team-price", json={"price": 9000}, headers=staff.origin)
        assert r.status_code == 200 and r.json()["outcome"]["team_price_by"] == STAFF
        db.expire_all()
        assert db.query(OfferEvent).filter_by(event_type="team_price").one().actor == STAFF

    def test_a_name_typed_by_a_signed_in_person_is_ignored(self, staff, db):  # noqa: F811
        sid = _evaluation(db)
        r = staff.post(f"/tradein/admin/outcomes/{sid}/team-price",
                       json={"actor": "The Managing Director", "price": 9000}, headers=staff.origin)
        assert r.json()["outcome"]["team_price_by"] == STAFF

    def test_every_outcome_action_takes_no_name_from_a_session(self, staff, db):  # noqa: F811
        sid = _evaluation(db)
        for action, body in (("team-price", {"price": 9000}), ("inspection", {"result": "pass"}),
                             ("purchase", {"price": 9000}), ("resale", {"list_price": 15000})):
            assert staff.post(f"/tradein/admin/outcomes/{sid}/{action}", json=body,
                              headers=staff.origin).status_code == 200, action
        db.expire_all()
        row = db.query(EvaluationOutcome).filter_by(valuation_session_id=sid).one()
        assert (row.team_price_by, row.inspected_by) == (STAFF, STAFF)
        actors = {e.actor for e in db.query(OfferEvent).filter(
            OfferEvent.event_type.in_(("team_price", "inspection", "purchase", "resale"))).all()}
        assert actors == {STAFF}

    def test_with_the_admin_key_a_name_is_still_required(self, client, db):  # noqa: F811
        sid = _evaluation(db)
        path = f"/tradein/admin/outcomes/{sid}/team-price"
        for body in ({"price": 9000}, {"actor": "", "price": 9000}, {"actor": " ", "price": 9000},
                     {"actor": "A", "price": 9000}):
            r = client.post(path, json=body, headers=client.admin)
            assert r.status_code == 422 and "say who is doing this" in r.json()["detail"], body
        r = client.post(path, json={"actor": "CX Achieng", "price": 9000}, headers=client.admin)
        assert r.status_code == 200 and r.json()["outcome"]["team_price_by"] == "CX Achieng"

    def test_a_listing_check_in_is_stored_under_the_email(self, staff, client, db):  # noqa: F811
        sid = _evaluation(db)
        ref = staff.post(f"/tradein/{sid}/listing-request", json={
            "customer_price": 60000, "contact_name": "Wanjiku Kamau", "contact_phone": "0712345678",
            "area": "Kasarani", "weekly_checkin_consent": True}).json()["reference"]
        r = staff.post(f"/tradein/admin/listing-requests/{ref}/check-in",
                       json={"outcome": "still_available"}, headers=staff.origin)
        assert r.status_code == 200 and r.json()["last_checkin_by"] == STAFF
        db.expire_all()
        assert db.query(ListingRequest).one().checkin_log[-1]["by"] == STAFF
        # With the key, the name is still asked for.
        staff.post("/tradein/staff/sign-out", headers=staff.origin)
        assert client.post(f"/tradein/admin/listing-requests/{ref}/check-in",
                           json={"outcome": "still_available"}, headers=client.admin).status_code == 422
        ok = client.post(f"/tradein/admin/listing-requests/{ref}/check-in",
                         json={"outcome": "no_answer", "staff_name": "VM Njeri"}, headers=client.admin)
        assert ok.status_code == 200 and ok.json()["last_checkin_by"] == "VM Njeri"

    def test_a_partner_action_is_stored_under_the_email(self, staff, db):  # noqa: F811
        r = staff.post("/tradein/partners/admin/qr", json={
            "partner": "mika", "channel": "shop", "shop": "Roysambu", "placement": "counter"},
            headers=staff.origin)
        assert r.status_code == 200, r.text
        db.expire_all()
        assert db.query(PartnerQrCode).filter_by(code=r.json()["code"]).one().created_by == STAFF

    def test_the_helper(self):
        from fastapi import HTTPException

        who = staff_auth.operator
        assert who(staff_auth.Staff(via="session", email=STAFF), "Anyone Else") == STAFF
        assert who(staff_auth.Staff(via="key"), "  CX Achieng ") == "CX Achieng"
        for typed in (None, "", "A"):
            with pytest.raises(HTTPException) as e:
                who(staff_auth.Staff(via="key"), typed)
            assert e.value.status_code == 422
        # A route handler called directly in a test (no dependency injection) behaves like the key path.
        assert who(object(), "Tech Otieno") == "Tech Otieno"


# ---------------------------------------------------------------------------
# 7. the pages, their policy, nginx and the deploy
# ---------------------------------------------------------------------------
GSI = "https://accounts.google.com/gsi/"


def _directives(csp: str) -> dict[str, list[str]]:
    out = {}
    for part in csp.split(";"):
        bits = part.split()
        if bits:
            out[bits[0]] = bits[1:]
    return out


def _assert_google_and_nothing_wider(csp: str, where: str) -> None:
    d = _directives(csp)
    assert d["default-src"] == ["'self'"], where
    assert d["script-src"] == ["'self'", GSI + "client"], where        # no inline, no eval, no CDN
    assert d["frame-src"] == [GSI], where
    assert d["connect-src"] == ["'self'", GSI], where
    assert GSI + "style" in d["style-src"], where
    assert d["form-action"] == ["'none'"] and d["base-uri"] == ["'none'"], where
    # Every Google source is the sign-in path, never the whole host or a wildcard.
    for source in re.findall(r"https://[^\s;\"']*google[^\s;\"']*", csp):
        if "fonts." in source:
            continue
        assert source.startswith(GSI), (where, source)
    assert "*" not in csp.replace("https:", "") and "unsafe-eval" not in csp, where
    assert "googleapis.com/auth" not in csp and "apis.google.com" not in csp, where


class TestPagesAndPolicy:
    pages = {name: (FRONTEND / name).read_text(encoding="utf-8")
             for name in ("evaluations-ops.html", "partners-ops.html")}
    auth_js = (FRONTEND / "staff-auth.js").read_text(encoding="utf-8")

    @pytest.mark.parametrize("name", ["evaluations-ops.html", "partners-ops.html"])
    def test_each_page_allows_googles_sign_in_and_nothing_wider(self, name):
        html = self.pages[name]
        csp = re.search(r'Content-Security-Policy" content="([^"]+)"', html).group(1)
        _assert_google_and_nothing_wider(csp, name)
        assert "<script>" not in html and "onclick=" not in html          # still no inline script
        assert html.index('src="staff-auth.js') < html.index(f'src="{name.replace(".html", ".js")}')
        assert 'src="https://' not in html                                 # Google's script is added by staff-auth.js

    @pytest.mark.parametrize("name", ["evaluations-ops.html", "partners-ops.html"])
    def test_each_page_has_the_google_button_and_the_key_fallback(self, name):
        html = self.pages[name]
        for element in ('id="oGoogleBox" hidden', 'id="oGoogleBtn"', 'id="oKeyBox" hidden', 'id="oNoGoogle"',
                        'id="oGateForm"', 'id="oKey"', 'id="oWho"', 'id="oSignOut"', 'id="oActorLabel"'):
            assert element in html, element
        assert "Google sign-in is not set up yet." in html
        assert "Sign in with your GreenBay Google account to continue." in html
        assert EM_DASH not in html

    def test_the_served_header_is_the_same_policy_and_forbids_framing(self):
        main = staff_auth   # the policy lives with the sign-in rules; app/main.py serves it

        _assert_google_and_nothing_wider(main.STAFF_PAGE_CSP, "staff_auth.STAFF_PAGE_CSP")
        assert _directives(main.STAFF_PAGE_CSP)["frame-ancestors"] == ["'none'"]
        assert main.STAFF_PAGES == {"/app/evaluations-ops.html", "/app/partners-ops.html"}
        for name, html in self.pages.items():
            meta = _directives(re.search(r'Content-Security-Policy" content="([^"]+)"', html).group(1))
            served = _directives(main.STAFF_PAGE_CSP)
            for directive in ("script-src", "frame-src", "connect-src", "style-src"):
                assert meta[directive] == served[directive], (name, directive)
        src = (BACKEND / "app" / "main.py").read_text(encoding="utf-8")
        assert 'if request.url.path in STAFF_PAGES:' in src and '"X-Frame-Options"] = "DENY"' in src
        assert 'response.headers["Content-Security-Policy"] = STAFF_PAGE_CSP' in src
        assert "from greenbay_ai_evaluator.api.staff_auth import STAFF_PAGE_CSP, STAFF_PAGES" in src

    def test_nginx_sends_the_same_policy_for_the_two_pages_only(self):
        main = staff_auth

        conf = (BACKEND / "nginx" / "nginx.conf").read_text(encoding="utf-8")
        start = conf.index(r"location ~ ^/app/(evaluations-ops|partners-ops)\.html$ {")
        block = conf[start:conf.index("# Static files caching (frontend)", start)]
        csp = re.search(r'add_header Content-Security-Policy "([^"]+)" always;', block).group(1)
        assert csp == main.STAFF_PAGE_CSP
        # add_header in a location replaces the server's, so each one is repeated.
        for header in ("X-Content-Type-Options", "Referrer-Policy", "Strict-Transport-Security",
                       "Permissions-Policy", "X-Frame-Options"):
            assert f"add_header {header} " in block, header
        assert "proxy_hide_header Content-Security-Policy;" in block and block.count("{") == block.count("}") == 1
        # The customer pages' policy is unchanged: no Google sign-in there.
        general = [ln for ln in conf[:start].splitlines() if "add_header Content-Security-Policy" in ln]
        assert len(general) == 1 and "accounts.google.com" not in general[0]
        assert "accounts.google.com" not in (FRONTEND / "index.html").read_text(encoding="utf-8")
        assert conf.count("{") == conf.count("}")

    def test_the_script_never_handles_the_cookie_and_keeps_the_key_out_of_urls(self):
        js = self.auth_js
        assert "document.cookie" not in js and "localStorage" not in js
        assert "'X-Admin-Key'" in js and "key=" not in js and "sessionStorage" in js
        assert "/tradein/staff/session" in js and "/tradein/staff/sign-out" in js and "'/staff/me'" in js
        assert "https://accounts.google.com/gsi/client" in js and "renderButton" in js
        assert "credentials: 'same-origin'" in js
        assert "prompt(" not in js            # no One Tap: the button only
        assert EM_DASH not in js

    @pytest.mark.parametrize("name", ["evaluations-ops.js", "partners-ops.js"])
    def test_each_page_script_uses_the_session_and_falls_back_to_the_key(self, name):
        js = (FRONTEND / name).read_text(encoding="utf-8")
        assert "GBStaff.boot({ start, gate });" in js and "GBStaff.gateShown();" in js
        assert "if (GBStaff.email()) return GBStaff.email();" in js       # no name to type when signed in
        assert "signedIn ? {} : { 'X-Admin-Key': key }" in js             # never both
        assert "Your sign-in has ended. Please sign in again." in js
        assert "$('#oSignOut').addEventListener('click', () => GBStaff.signOut());" in js

    def test_the_deploy_workflow_carries_both_settings_in_all_three_places(self):
        yml = (REPO / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8")
        for name in ("GOOGLE_OAUTH_CLIENT_ID", "STAFF_EMAIL_DOMAINS"):
            assert f"          {name}: ${{{{ vars.{name} }}}}\n" in yml, name      # the env: block
            envs = re.search(r"^\s+envs: (.+)$", yml, re.M).group(1).split(",")
            assert name in envs, name                                               # the envs: list
            loop = re.search(r"for _v in ([A-Z0-9_ ]+); do", yml).group(1).split()
            assert name in loop, name                                               # the loop that writes .env
        # The signing secret travels the same way, as a secret, and only when it is set.
        assert "          SECRET_KEY: ${{ secrets.SECRET_KEY }}\n" in yml
        assert "SECRET_KEY" in re.search(r"^\s+envs: (.+)$", yml, re.M).group(1).split(",")
        assert "SECRET_KEY" in re.search(r"for _v in ([A-Z0-9_ ]+); do", yml).group(1).split()

    def test_env_example_documents_them(self):
        text = (BACKEND / "env.example").read_text(encoding="utf-8")
        assert "\nGOOGLE_OAUTH_CLIENT_ID=\n" in text and "\nSTAFF_EMAIL_DOMAINS=greenbay.market\n" in text
        assert "\nSECRET_KEY=\n" in text                       # still no value committed
        assert "Authorised" in text and "No redirect URI" in text
        assert EM_DASH not in text[text.index("Staff sign-in with Google"):text.index("GOOGLE_OAUTH_CLIENT_ID=\n")]

    def test_the_deploy_check_reports_sign_in_and_keeps_using_the_key(self, client, monkeypatch):
        import importlib.util

        path = BACKEND / "scripts" / "e2e_check.py"
        spec = importlib.util.spec_from_file_location("e2e_check_staff_under_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        class _Requests:
            @staticmethod
            def get(url, headers=None, timeout=None, allow_redirects=True):
                return client.get(url.replace(mod.BASE, ""), headers=headers or {})

        monkeypatch.setattr(mod, "requests", _Requests)
        mod.results.clear()
        mod.staff_sign_in()
        assert [ok for ok, _ in mod.results] == [True, True, True, True], mod.results
        assert any("Google sign-in is ON for greenbay.market" in label for _, label in mod.results)
        monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "")
        mod.results.clear()
        mod.staff_sign_in()
        assert all(ok for ok, _ in mod.results)
        assert any("OFF, the staff pages ask for the admin key" in label for _, label in mod.results)
        src = path.read_text(encoding="utf-8")
        assert '"X-Admin-Key": KEY' in src and "staff/session" not in src   # it never signs in

    def test_the_routes_are_mounted_before_the_session_wildcard(self):
        src = (BACKEND / "app" / "main.py").read_text(encoding="utf-8")
        assert src.index("include_router(staff_router") < src.index("include_router(evaluator_router")
        paths = {(r.path, tuple(sorted(r.methods))) for r in staff_router.staff_router.routes}
        assert paths == {("/staff/config", ("GET",)), ("/staff/session", ("POST",)),
                         ("/staff/me", ("GET",)), ("/staff/sign-out", ("POST",))}
