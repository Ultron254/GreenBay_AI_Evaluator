"""Staff sign-in routes, mounted under /tradein (before the evaluator router,
whose GET /{session_id} is a wildcard). The rules are in api/staff_auth.py.

  GET  /tradein/staff/config     public. What the staff pages need to draw
                                 the sign-in: the Google client ID (a public
                                 value by design) and whether sign-in is on.
  POST /tradein/staff/session    {"credential": "<Google ID token>"}. Verifies
                                 it on the server and sets the session cookie.
  GET  /tradein/staff/me         who is signed in (a session, or the admin key).
  POST /tradein/staff/sign-out   clears the cookie.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request, Response
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field

from greenbay_ai_evaluator.api import security, staff_auth

staff_router = APIRouter()

NO_STORE = {"Cache-Control": "no-store"}


class GoogleCredential(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential: str = Field(..., min_length=20, max_length=8192, description="The Google ID token")


def _set_cookie(response: Response, value: str) -> None:
    response.set_cookie(
        key=staff_auth.SESSION_COOKIE, value=value, max_age=staff_auth.SESSION_MAX_AGE,
        path="/", secure=True, httponly=True, samesite="lax",
    )


def _clear_cookie(response: Response) -> None:
    response.delete_cookie(
        key=staff_auth.SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax",
    )


@staff_router.get("/staff/config")
def staff_config(response: Response):
    """Public: nothing here is secret. The client ID is printed in every
    Google sign-in page by design; why sign-in is off is not said."""
    response.headers.update(NO_STORE)
    enabled = staff_auth.sign_in_enabled()
    return {
        "google_sign_in": enabled,
        "google_client_id": staff_auth.google_client_id() if enabled else "",
        "domains": list(staff_auth.allowed_domains()),
        "message": "" if enabled else staff_auth.NOT_SET_UP,
        "session_days": staff_auth.SESSION_DAYS,
    }


@staff_router.post("/staff/session")
def staff_sign_in(body: GoogleCredential, request: Request, response: Response):
    """Trade a Google ID token for a staff session cookie."""
    response.headers.update(NO_STORE)
    if not staff_auth.sign_in_enabled():
        raise HTTPException(status_code=503, detail=staff_auth.NOT_SET_UP)
    # A sign-in is a state change too: it must be started from our own page,
    # so no other site can sign a browser in behind someone's back.
    staff_auth.require_same_origin(request)
    try:
        email = staff_auth.verify_google_credential(body.credential)
        token = staff_auth.sign_session(email)
    except staff_auth.StaffAuthError as e:
        raise HTTPException(status_code=e.status, detail=e.message)
    _set_cookie(response, token)
    logger.info(f"Staff sign-in: {email}")
    expires = datetime.now(timezone.utc) + timedelta(seconds=staff_auth.SESSION_MAX_AGE)
    return {"signed_in": True, "via": "session", "email": email, "expires_at": expires.isoformat()}


@staff_router.get("/staff/me")
def staff_me(request: Request, response: Response):
    """Who the caller is. 401 when nobody is signed in."""
    response.headers.update(NO_STORE)
    email = staff_auth.session_email(request)
    if email and not staff_auth.cross_site_problem(request):
        return {"signed_in": True, "via": "session", "email": email}
    if security.presented_is_admin_key(
        key=request.query_params.get("key", ""), x_admin_key=request.headers.get("x-admin-key", ""),
    ):
        return {"signed_in": True, "via": "key", "email": None}
    raise HTTPException(status_code=401, detail="Not signed in.", headers=NO_STORE)


@staff_router.post("/staff/sign-out")
def staff_sign_out(request: Request, response: Response):
    """Clear the session cookie. Always answers 200: signing out of nothing is
    not an error. Refused from another site, so nobody can be signed out by a
    page they happen to visit."""
    response.headers.update(NO_STORE)
    staff_auth.require_same_origin(request)
    email = staff_auth.session_email(request)
    _clear_cookie(response)
    if email:
        logger.info(f"Staff sign-out: {email}")
    return {"signed_in": False}
