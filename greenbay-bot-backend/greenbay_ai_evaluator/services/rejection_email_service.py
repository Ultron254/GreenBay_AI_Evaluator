"""Emails for a customer who turned the cash offer down (Nov 2026).

Two choices each reach their own team in the customer's country:

* "Talk to our team"                  the market's CX list calls them back
* "List it on GreenBay at my price"   the market's vendor managers confirm
                                      the listing and check in every week

Recipients come from the environment, one list per team and market:

    CX_TEAM_EMAILS_KE / _UG / _NG
    VENDOR_MANAGER_EMAILS_KE / _UG / _NG

A blank list falls back to that market's lead recipients
(TEAM_NOTIFICATION_EMAILS, _UG, _NG), so both emails work before the real
lists are known and can be changed with no code change.

Test records (ZZTEST, ZZSMOKE, ...) never reach a market team: they go to
TEAM_NOTIFICATION_EMAILS_TEST only and their subject starts with [TEST].

Transport and failure handling are the evaluator's existing ones
(email_service._send_ses: SMTP when SMTP_HOST is set, else SES). Sending runs
on a daemon thread and never raises, so it cannot break the customer's
request.
"""

from __future__ import annotations

import threading
from datetime import datetime
from html import escape as html_escape, unescape as html_unescape
from typing import Any

from loguru import logger

from greenbay_ai_evaluator.engine.value_policy import grade_label
from greenbay_ai_evaluator.services import email_service
from greenbay_ai_evaluator.services.improved_offer import listing_split

CX = "cx"
VENDOR_MANAGERS = "vendor_managers"

_TEAM_SETTING = {
    CX: "cx_team_emails_{market}",
    VENDOR_MANAGERS: "vendor_manager_emails_{market}",
}

_ACCENT = "#14532d"


# ---------------------------------------------------------------------------
# Recipients
# ---------------------------------------------------------------------------
def _split(raw: Any) -> list[str]:
    return [e.strip() for e in str(raw or "").split(",") if e.strip()]


def is_test_record(snapshot: dict[str, Any] | None) -> bool:
    """A probe row by the project's markers (ZZTEST, ZZSMOKE, ...), read off
    the evaluation's seller name and model and the listing's contact name."""
    s = snapshot or {}
    if s.get("is_test"):
        return True
    return email_service._is_test_record({
        "seller_name": f"{s.get('seller_name') or ''} {s.get('contact_name') or ''}",
        "model": s.get("model"),
    })


def team_recipients(team: str, country: str | None) -> list[str]:
    """The configured list for one team in one market, falling back to that
    market's lead recipients when the list is blank."""
    from app.config import get_settings

    market = (country or "KE").strip().upper()
    if market not in email_service._MARKET_NAMES:
        market = "KE"
    setting = _TEAM_SETTING[team].format(market=market.lower())
    configured = _split(getattr(get_settings(), setting, ""))
    return configured or email_service._recipients(market)


def recipients_for(team: str, snapshot: dict[str, Any] | None) -> list[str]:
    """Who gets this email. A test record goes to the tester only."""
    if is_test_record(snapshot):
        from app.config import get_settings

        return _split(getattr(get_settings(), "team_notification_emails_test", ""))
    return team_recipients(team, email_service._market(snapshot))


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------
def session_reference(session_id: Any) -> str:
    """The reference the customer sees on their screen for an evaluation."""
    return f"GB-{str(session_id or '')[:8]}"


def _item(s: dict[str, Any]) -> str:
    if s.get("item_summary"):
        return str(s["item_summary"])
    return " ".join(
        p for p in (
            str(s.get("brand") or "").strip(),
            str(s.get("model") or "").strip(),
            str(s.get("category") or "").replace("_", " ").strip(),
        ) if p
    ) or "Appliance"


def _money(currency: str, amount: Any) -> str:
    return email_service._format_money(currency, amount)


def _date(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%d %b %Y")
    return str(value or "")


def _subject_prefix(s: dict[str, Any]) -> str:
    market = email_service._market(s)
    prefix = f"[GreenBay {email_service._MARKET_NAMES[market]}] "
    return ("[TEST] " + prefix) if is_test_record(s) else prefix


def _photo_rows(s: dict[str, Any]) -> tuple[str, list[str]]:
    urls = [u for u in (s.get("image_urls") or []) if u]
    return email_service._photo_status(urls, s), urls


def _render(
    heading: str, lead: str, rows: list[tuple[str, str]], image_urls: list[str], footer: str,
) -> tuple[str, str]:
    """(text, html) for one email. Row values may carry the phone's links."""
    text = lead + "\n\n" + "\n".join(
        f"{label}: {html_unescape(email_service._strip_html(value))}" for label, value in rows
    )
    if image_urls:
        text += "\n\nPhotos (links valid 7 days):\n" + "\n".join(image_urls)
    text += f"\n\n{footer}\n"

    html_rows = "".join(
        f"<tr><td style='padding:6px 12px;font-weight:600;color:{_ACCENT};vertical-align:top;'>"
        f"{html_escape(label)}</td><td style='padding:6px 12px;'>{value}</td></tr>"
        for label, value in rows
    )
    html_images = ""
    if image_urls:
        thumbs = "".join(
            f"<a href='{u}'><img src='{u}' alt='photo' "
            "style='width:150px;height:150px;object-fit:cover;"
            "border-radius:6px;margin:4px;border:1px solid #ddd;'></a>"
            for u in image_urls
        )
        html_images = (
            "<h3 style='margin-top:20px;color:#334155;font-size:15px;'>"
            "Customer photos <span style='font-weight:400;color:#888;'>"
            "(links valid 7 days)</span></h3>"
            f"<div>{thumbs}</div>"
        )
    html = (
        "<div style='font-family:Arial,sans-serif;max-width:700px;'>"
        f"<h2 style='color:{_ACCENT};'>{html_escape(heading)}</h2>"
        f"<p style='font-size:15px;font-weight:600;color:{_ACCENT};'>{html_escape(lead)}</p>"
        "<table style='border-collapse:collapse;width:100%;'>"
        f"{html_rows}</table>"
        f"{html_images}"
        f"<p style='color:#666;font-size:12px;margin-top:16px;'>{html_escape(footer)}</p></div>"
    )
    return text, html


def _safe(value: Any, fallback: str = "Not given") -> str:
    text = str(value or "").strip()
    return html_escape(text) if text else fallback


def build_cx_callback_email(s: dict[str, Any]) -> tuple[str, str, str]:
    """(subject, text, html): the customer chose "Talk to our team".

    *s* is ``email_service.snapshot_session(vs)`` plus ``customer_price`` and
    ``improved_offer`` (either may be missing).
    """
    currency = s.get("currency_code") or "KES"
    market = email_service._market(s)
    item = _item(s)
    offer = s.get("opening_offer")
    improved = s.get("improved_offer")
    wanted = s.get("customer_price") or s.get("seller_asking_price")
    reference = session_reference(s.get("id"))
    name = str(s.get("seller_name") or "").strip() or "The customer"
    phone = str(s.get("seller_phone") or "").strip()
    photo_status, image_urls = _photo_rows(s)

    subject = (
        f"{_subject_prefix(s)}Call back: {item}, offer {_money(currency, offer)} ({reference})"
    )
    lead = (
        f"{name} turned down our offer and asked to talk to our team. "
        + (f"Call {phone}." if phone else "No phone was captured.")
    )
    age = s.get("age_years")
    rows: list[tuple[str, str]] = [
        ("Reference", reference),
        ("Market", f"{email_service._MARKET_NAMES[market]} ({currency})"),
        ("Customer chose", "Talk to our team"),
        ("Who to call", _safe(s.get("seller_name"))),
        ("Phone", email_service._phone_actions(s.get("seller_phone")) if phone else "Not given"),
        ("Item", html_escape(item)),
        ("Condition", _safe(s.get("condition_grade") and f"Grade {grade_label(s.get('condition_grade'))}")),
        ("Age", f"{age:g} years" if isinstance(age, (int, float)) else "Not given"),
        ("Our offer", _money(currency, offer)),
        ("Improved offer", _money(currency, improved) if improved else "None made"),
        ("Customer's price", _money(currency, wanted) if wanted else "Not given"),
        ("Photos", photo_status),
    ]
    heading = f"Call back: {email_service._MARKET_NAMES[market]} trade-in"
    text, html = _render(
        heading, lead, rows, image_urls,
        "Automated notification from the GreenBay AI Evaluator.",
    )
    return subject, text, html


def build_listing_request_email(s: dict[str, Any]) -> tuple[str, str, str]:
    """(subject, text, html): the customer chose to list at their own price.

    *s* is ``listing_request_service.snapshot(listing)`` plus the session's
    ``image_urls`` / ``image_s3_keys``.
    """
    currency = s.get("currency_code") or "KES"
    market = email_service._market(s)
    item = _item(s)
    price = s.get("customer_price")
    pct = s.get("commission_pct") or 0
    keeps, fee = listing_split(price, pct)
    reference = str(s.get("reference") or "")
    name = str(s.get("contact_name") or "").strip() or "The customer"
    phone = str(s.get("contact_phone") or "").strip()
    improved = s.get("improved_offer")
    photo_status, image_urls = _photo_rows(s)

    subject = (
        f"{_subject_prefix(s)}Listing request: {item}, {_money(currency, price)} ({reference})"
    )
    lead = (
        f"{name} wants to list this item on GreenBay at {_money(currency, price)}. "
        f"Call {phone} to confirm the listing, then check in every week."
    )
    rows: list[tuple[str, str]] = [
        ("Reference", html_escape(reference)),
        ("Market", f"{email_service._MARKET_NAMES[market]} ({currency})"),
        ("Customer chose", "List it on GreenBay at their own price"),
        ("Who to call", _safe(s.get("contact_name"))),
        ("Phone", email_service._phone_actions(s.get("contact_phone"))),
        ("Email", _safe(s.get("contact_email"))),
        ("Area or town", _safe(s.get("contact_area"))),
        ("Item", html_escape(item)),
        ("Condition", _safe(s.get("condition_grade") and f"Grade {grade_label(s.get('condition_grade'))}")),
        ("Customer's price", _money(currency, price)),
        (
            "Commission",
            f"{pct:g}% platform fee, taken only when it sells: {_money(currency, fee)}. "
            f"The customer keeps {100 - pct:g}%: {_money(currency, keeps)}.",
        ),
        ("Our offer", _money(currency, s.get("opening_offer"))),
        ("Improved offer", _money(currency, improved) if improved else "None made"),
        ("Where the item is", "With the customer until it sells"),
        (
            "Weekly check-in",
            "Your duty. The customer agreed to a weekly call or WhatsApp"
            + (f" on {_date(s.get('consent_at'))}" if s.get("consent_at") else "")
            + ". Confirm the item is still available, unsold and in good condition, "
            "then record the outcome."
            + (f" First check-in due {_date(s.get('next_checkin_due'))}."
               if s.get("next_checkin_due") else ""),
        ),
        ("Photos", photo_status),
        ("Evaluation", session_reference(s.get("valuation_session_id"))),
    ]
    heading = f"Listing request: {email_service._MARKET_NAMES[market]}"
    text, html = _render(
        heading, lead, rows, image_urls,
        "Record each check-in on the Listings tab of the evaluations page "
        f"(reference {reference}). Automated notification from the GreenBay AI Evaluator.",
    )
    return subject, text, html


# ---------------------------------------------------------------------------
# Sending (fire and forget)
# ---------------------------------------------------------------------------
def _send_async(label: str, team: str, snapshot: dict[str, Any], builder) -> None:
    def _worker():
        try:
            recipients = recipients_for(team, snapshot)
            if not recipients:
                logger.warning(f"Email: no recipients for {label} ({team}); not sent")
                return
            subject, text, html = builder(snapshot)
            email_service._send_ses(subject, text, html, recipients)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Email: {label} worker failed: {e}")

    try:
        threading.Thread(target=_worker, daemon=True).start()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Email: could not start {label} thread: {e}")


def send_outcome_email_to(team: str, snapshot: dict[str, Any], outcome: str, extra: str = "") -> None:
    """The evaluator's standard outcome email, sent to one of the two teams
    instead of the market's lead list. Never raises."""
    _send_async(
        f"{outcome} outcome", team, snapshot,
        lambda s: email_service.build_outcome_email(s, outcome, extra),
    )


def send_cx_callback_email(snapshot: dict[str, Any]) -> None:
    """Tell the market's CX list to call this customer back. Never raises."""
    _send_async("CX call-back", CX, snapshot, build_cx_callback_email)


def send_listing_request_email(snapshot: dict[str, Any]) -> None:
    """Tell the market's vendor managers about a new listing. Never raises."""
    _send_async("listing request", VENDOR_MANAGERS, snapshot, build_listing_request_email)
