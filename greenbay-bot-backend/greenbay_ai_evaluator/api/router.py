"""
FastAPI router for the GreenBay AI Evaluator.

Endpoints:
  POST  /evaluate              — Run deterministic valuation
  POST  /{session_id}/counter  — Process a seller counter-offer
  GET   /{session_id}          — Retrieve full session detail
"""

from __future__ import annotations

import asyncio
import base64
import io
import time
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, UploadFile
from loguru import logger
from sqlalchemy.orm import Session

from app.database.db import get_db
from greenbay_ai_evaluator.api.security import (
    presented_is_admin_key,
    verify_admin_key,
    verify_readonly_or_admin_key,
)
from greenbay_ai_evaluator.api.staff_auth import Staff, staff_or_none
from greenbay_ai_evaluator.api.schemas import (
    AcceptOfferResponse,
    CounterRequest,
    CounterResponse,
    DecisionLedgerOut,
    EvaluateRequest,
    EvaluateResponse,
    ExpertFeedbackRequest,
    ExpertFeedbackResponse,
    InventoryStatsOut,
    NegotiationRoundOut,
    PickupNotifyRequest,
    PickupNotifyResponse,
    RejectionChoiceRequest,
    RejectionChoiceResponse,
    RelatedProductOut,
    SessionDetailResponse,
)
from greenbay_ai_evaluator.config import (
    CONDITION_GRADE_MAP,
    PICKUP_WHATSAPP,
    get_currency_config,
    local_units_per_kes,
    normalise_country,
    uses_kes_reference_data,
)
# NEGOTIATION PAUSED -- imports kept for future re-enablement
# from greenbay_ai_evaluator.engine.negotiation_engine import (
#     NegotiationState,
#     process_counter,
# )
from greenbay_ai_evaluator.engine.offer_engine import (
    Comparable,
    PricingPolicyData,
    _round_kes_500,
    _round_price,
    compute_valuation,
    reconcile_retail_price,
)
from greenbay_ai_evaluator.engine.value_policy import grade_label, reconcile_grade
from greenbay_ai_evaluator.services.reference_data_service import (
    lookup_matrix,
    lookup_sales_stock,
    get_category_acquisition_ratio,
)
from greenbay_ai_evaluator.models.evaluator_models import (
    DecisionLedger,
    NegotiationRound,
    PricingPolicy,
    ValuationSession,
)
from greenbay_ai_evaluator.services.comparables_service import ComparablesResult, get_comparables
from greenbay_ai_evaluator.services.image_quality_service import (
    score_images,
    score_images_with_rejections,
)
from greenbay_ai_evaluator.services.market_price_service import (
    internet_lookup_outage,
    search_internet_price,
)
from greenbay_ai_evaluator.services.marketplace_scraper import get_marketplace_prices
from greenbay_ai_evaluator.services.risk_service import assess_risk
from greenbay_ai_evaluator.services.vision_service import analyze_images
from greenbay_ai_evaluator.services.google_lens_service import identify_product_multi
# CR-2: Self-learning pricing from Google Sheet
from greenbay_ai_evaluator.services.pricing_learner import get_historical_price
# CR-3: Image duplicate detection
from greenbay_ai_evaluator.services.image_hash_service import (
    check_duplicates,
    store_session_hashes,
)

from app.database.models import ExpertPriceFeedback, PickupRequest, ShopifyProduct, TradeInSession
# Airtable backup data repository (write-only; never blocks the response)
from greenbay_ai_evaluator.services.airtable_service import (
    get_historical_accuracy_ratio,
    write_evaluation_async as airtable_write_async,
)

from greenbay_ai_evaluator.partners import service as partner_service
# Outcome ledger (v6.5): offer-time snapshot, shadow offer, customer decisions.
from greenbay_ai_evaluator.services import outcome_service

evaluator_router = APIRouter()


class _KesOnlySource(Exception):
    """Raised inside a price-source block to skip a Kenya-only (KES) source
    for a Uganda/Nigeria evaluation. Caught before the generic handler so the
    skip is not recorded as an outage."""


# Sources the wizard uses for its per-category retail guess. Anything else is
# a real price (user, Google Lens, WhatsApp estimate...).
_CATEGORY_DEFAULT_SOURCES = frozenset({"category_default", "default", ""})


def _is_category_default_source(source: str | None) -> bool:
    return (source or "").strip().lower() in _CATEGORY_DEFAULT_SOURCES


# ---------------------------------------------------------------------------
# Live service health-check (issue: "I don't know what's broken in prod")
# Key-gated. Makes REAL calls to each dependency, never raises.
# GET /tradein/health/services?key=...
# ---------------------------------------------------------------------------
@evaluator_router.get("/health/services")
def health_services(
    fresh: bool = False,
    _: bool = Depends(verify_readonly_or_admin_key),
    is_admin: bool = Depends(presented_is_admin_key),
):
    """Run live probes against every external dependency.

    Gated by DASHBOARD_KEY or READONLY_DASHBOARD_KEY (header X-Admin-Key or
    ?key=) so the report, which can include error snippets, is not
    publicly exposed.

    The two billed price-lookup probes (gemini_search_newprice,
    perplexity_sonar) reuse their last result; ``?fresh=true`` forces a real
    lookup, e.g. right after topping up Perplexity credits. Because that
    spends money, fresh=true needs the admin key — a polling reader must not
    be able to bill the account, by mistake or in a loop.
    """
    from greenbay_ai_evaluator.services.live_healthcheck_service import (
        run_live_healthcheck,
    )
    if fresh and not is_admin:
        raise HTTPException(
            status_code=403,
            detail="fresh=true makes billed calls and requires the admin key.",
        )
    return run_live_healthcheck(fresh=fresh)


@evaluator_router.get("/dashboard/metrics")
def dashboard_metrics(
    days: int = 30,
    db: Session = Depends(get_db),
    _: bool = Depends(verify_readonly_or_admin_key),
):
    """Pricing/performance metrics for the ops dashboard (gated)."""
    from greenbay_ai_evaluator.services.evaluator_metrics_service import (
        compute_evaluator_metrics,
    )
    return compute_evaluator_metrics(db, days=max(1, min(days, 365)))


@evaluator_router.get("/dashboard/calibration")
def dashboard_calibration(
    db: Session = Depends(get_db),
    _: bool = Depends(verify_readonly_or_admin_key),
):
    """Back-test the pricing policy against real sold prices (issue #12, gated)."""
    from greenbay_ai_evaluator.services.calibration_service import compute_calibration
    return compute_calibration(db)


@evaluator_router.get("/dashboard")
def dashboard_page():
    """Serve the single-page ops dashboard shell (NOT gated).

    The HTML itself contains no data — it asks for the access key and then
    fetches the gated /dashboard/metrics and /health/services endpoints with
    it. This lets the home page link to the dashboard without leaking the key.
    """
    from fastapi.responses import HTMLResponse
    from greenbay_ai_evaluator.api.dashboard_page import DASHBOARD_HTML
    return HTMLResponse(content=DASHBOARD_HTML)


# ---------------------------------------------------------------------------
# Airtable backfill (issue #2/#9): replay fallback queue + backfill DB rows
# that were never written to Airtable (e.g. the silent stop since May 22).
# dry_run=true previews; pass dry_run=false to actually write.
# ---------------------------------------------------------------------------
@evaluator_router.post("/admin/airtable-backfill")
def airtable_backfill(
    since: str = "2026-05-22",
    dry_run: bool = True,
    limit: int = 2000,
    db: Session = Depends(get_db),
    _: bool = Depends(verify_admin_key),
):
    """Backfill Airtable from ValuationSession rows + replay the fallback queue.

    De-dupes against existing Airtable rows via the 'Ref: <id8>' marker in Notes.
    """
    from datetime import datetime as _dt
    try:
        since_dt = _dt.fromisoformat(since)
    except ValueError:
        raise HTTPException(status_code=400, detail="since must be YYYY-MM-DD")

    from greenbay_ai_evaluator.services.airtable_service import (
        _get_config, list_records_paginated, write_evaluation, retry_failed_writes,
    )

    cfg = _get_config()
    if cfg is None:
        raise HTTPException(status_code=400, detail="Airtable not configured")

    # 1. Existing refs already in Airtable (dedupe) — scan Notes for 'Ref: xxxxxxxx'.
    existing_refs: set[str] = set()
    try:
        for rec in list_records_paginated(cfg, fields=["Notes"]):
            note = (rec.get("fields", {}) or {}).get("Notes", "") or ""
            m = _re.search(r"Ref:\s*([0-9a-f]{8})", note)
            if m:
                existing_refs.add(m.group(1))
    except Exception as e:
        logger.warning(f"Backfill: could not list existing Airtable refs: {e}")

    # 2. Candidate sessions since the cutoff.
    sessions = (
        db.query(ValuationSession)
        .filter(ValuationSession.created_at >= since_dt)
        .order_by(ValuationSession.created_at.asc())
        .limit(max(1, min(limit, 10000)))
        .all()
    )

    to_write = [vs for vs in sessions if vs.id[:8] not in existing_refs]

    result: dict[str, Any] = {
        "since": since,
        "dry_run": dry_run,
        "sessions_found": len(sessions),
        "already_in_airtable": len(sessions) - len(to_write),
        "to_backfill": len(to_write),
        "written": 0,
        "failed": 0,
        "fallback_replayed": 0,
        "samples": [
            {"id": vs.id[:8], "product": f"{vs.brand} {vs.model} {vs.category}",
             "ai_price": vs.opening_offer, "date": str(getattr(vs, "created_at", ""))}
            for vs in to_write[:10]
        ],
    }

    if dry_run:
        return result

    # 3. Replay disk fallback queue first.
    try:
        result["fallback_replayed"] = retry_failed_writes()
    except Exception as e:
        logger.warning(f"Backfill: fallback replay failed: {e}")

    # 4. Write missing sessions.
    for vs in to_write:
        try:
            payload = _build_airtable_payload_from_session(vs)
            if write_evaluation(payload):
                result["written"] += 1
            else:
                result["failed"] += 1
        except Exception as e:
            logger.warning(f"Backfill: session {vs.id[:8]} failed: {e}")
            result["failed"] += 1

    logger.info(
        f"Airtable backfill complete: written={result['written']} "
        f"failed={result['failed']} replayed={result['fallback_replayed']}"
    )
    return result


@evaluator_router.post("/admin/airtable-patch-missing")
def airtable_patch_missing(
    since: str = "2026-04-01",
    dry_run: bool = True,
    limit: int = 5000,
    include_new_price: bool = False,
    db: Session = Depends(get_db),
    _: bool = Depends(verify_admin_key),
):
    """Backfill EMPTY columns on existing Airtable rows from stored sessions.

    Matches a row to its session via the 'Ref: <id8>' marker in Notes (or, for
    older rows, by Model Number + AI price). Only currently-empty fields are
    patched, so it is idempotent.

    Safely fills: Country, Currency, Customer Asking Price, Name, Phone.

    NOTE: 'New Price (Estimate)' is NOT backfilled by default, because sessions
    created before the Gemini fix stored the old hallucinated category default
    (45000/65000). Pass include_new_price=true ONLY if you accept those legacy
    values; real historical new-prices require a Gemini re-pricing pass instead.
    """
    from datetime import datetime as _dt
    try:
        since_dt = _dt.fromisoformat(since)
    except ValueError:
        raise HTTPException(status_code=400, detail="since must be YYYY-MM-DD")

    from greenbay_ai_evaluator.services.airtable_service import (
        _get_config, find_record_by_ref, find_record_by_model_price, patch_record_by_id,
    )
    if _get_config() is None:
        raise HTTPException(status_code=400, detail="Airtable not configured")

    sessions = (
        db.query(ValuationSession)
        .filter(ValuationSession.created_at >= since_dt)
        .order_by(ValuationSession.created_at.asc())
        .limit(max(1, min(limit, 20000)))
        .all()
    )

    result: dict[str, Any] = {
        "since": since, "dry_run": dry_run,
        "sessions_scanned": len(sessions),
        "rows_matched": 0, "rows_patched": 0, "no_match": 0, "already_full": 0,
        "samples": [],
    }

    def _empty(v) -> bool:
        return v is None or v == "" or v == 0

    for vs in sessions:
        # Prefer the exact Ref marker; fall back to Model+AI-price for older rows
        # that were written before the Ref marker existed.
        rec = find_record_by_ref(str(vs.id)[:8])
        if not rec and vs.model and vs.opening_offer:
            rec = find_record_by_model_price(vs.model, float(vs.opening_offer))
        if not rec:
            result["no_match"] += 1
            continue
        result["rows_matched"] += 1
        cur = rec["fields"]
        desired = {
            "Country": getattr(vs, "country", "KE") or "KE",
            "Currency": getattr(vs, "currency_code", "KES") or "KES",
            "Customer Asking Price (KES)": float(vs.seller_asking_price or 0),
            "Customer Name": vs.seller_name or "",
            "Customer Phone": vs.seller_phone or "",
        }
        if include_new_price:
            desired["New Price (Estimate)"] = float(getattr(vs, "retail_price", 0) or 0)
        patch = {k: v for k, v in desired.items() if _empty(cur.get(k)) and not _empty(v)}
        if not patch:
            result["already_full"] += 1
            continue
        if len(result["samples"]) < 10:
            result["samples"].append({"id": str(vs.id)[:8], "patch": patch})
        if dry_run:
            continue
        if patch_record_by_id(rec["id"], patch):
            result["rows_patched"] += 1

    logger.info(
        f"Airtable patch-missing: matched={result['rows_matched']} "
        f"patched={result['rows_patched']} no_match={result['no_match']}"
    )
    return result


_AUDIT_COLS = [
    "Date Submitted", "Brand", "Model Number", "Category", "Condition",
    "AI Evaluated Price (KES)", "New Price (Estimate)", "Vertex AI Price (KES)",
    "Customer Asking Price (KES)", "Customer Name", "Customer Phone",
    "Country", "Currency", "AI Pricing Justification", "Notes",
]


def _at_empty(v) -> bool:
    return v is None or v == 0 or (isinstance(v, str) and not v.strip())


@evaluator_router.get("/admin/tracker-analysis")
def tracker_analysis(_: bool = Depends(verify_readonly_or_admin_key)):
    """Read-only dump of the 'Customer Initiated Evaluation' tracker rows so the
    AI vs internal/new-price accuracy can be analysed off the real numbers."""
    from greenbay_ai_evaluator.services import reference_data_service as rds
    gc = rds._get_gspread_client()
    if gc is None:
        raise HTTPException(status_code=400, detail="no gspread client")
    try:
        ss = gc.open_by_key(rds.EVAL_TRACKER_SHEET_ID)
        try:
            ws = ss.worksheet(rds.EVAL_TRACKER_TAB)
        except Exception:
            ws = ss.sheet1
        values = ws.get_all_values()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"sheet read failed: {e}")

    hidx, cmap = rds._find_header_index(values)
    if hidx < 0:
        return {"error": "header not found", "first_rows": values[:6]}

    def cell(row, key):
        i = cmap.get(key)
        return row[i] if i is not None and i < len(row) else ""

    rows = []
    for row in values[hidx + 1:]:
        if not any(str(c).strip() for c in row):
            continue
        rows.append({
            "item": cell(row, "item"),
            "model": cell(row, "model"),
            "condition": cell(row, "condition"),
            "age": cell(row, "age"),
            "new_price": cell(row, "new_price"),
            "ai_price": cell(row, "ai_price"),
            "confidence": cell(row, "ai_confidence"),
            "customer_price": cell(row, "customer_price"),
            "internal_price": cell(row, "internal_price"),
            "final_price": cell(row, "final_price"),
            "accepted": cell(row, "accepted"),
            # Notes carries the "Ref: <session>" marker — needed to correlate
            # tracker rows with Airtable/DB records during ops verification.
            "notes": cell(row, "notes"),
        })
    return {"count": len(rows), "rows": rows}


@evaluator_router.get("/admin/accuracy-report")
def accuracy_report(_: bool = Depends(verify_readonly_or_admin_key)):
    """Measured pricing accuracy vs the internal team, plus the calibrated
    acquisition ratios currently in force. This is THE weekly number to watch:
    'within_15pct' should trend up as the calibration loop learns."""
    import statistics as _st
    from greenbay_ai_evaluator.services import reference_data_service as rds

    gc = rds._get_gspread_client()
    if gc is None:
        raise HTTPException(status_code=400, detail="no gspread client")
    try:
        ws = gc.open_by_key(rds.EVAL_TRACKER_SHEET_ID).worksheet(rds.EVAL_TRACKER_TAB)
        values = ws.get_all_values()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"sheet read failed: {e}")

    hidx, cmap = rds._find_header_index(values)
    if hidx < 0:
        return {"error": "header not found"}

    def cell(row, key):
        i = cmap.get(key)
        return row[i] if i is not None and i < len(row) else ""

    def _num(s):
        s = str(s or "").replace(",", "").replace("%", "").strip()
        try:
            v = float(s)
            return v if v > 0 else None
        except ValueError:
            return None

    pairs = []  # (category, ai, internal, err)
    for row in values[hidx + 1:]:
        ai = _num(cell(row, "ai_price"))
        internal = _num(cell(row, "internal_price")) or _num(cell(row, "final_price"))
        if not ai or not internal or internal < 500:
            continue
        cat = rds._infer_category_from_text(cell(row, "item"))
        pairs.append((cat, ai, internal, (ai - internal) / internal))

    def _stats(errs):
        if not errs:
            return None
        a = [abs(e) for e in errs]
        return {
            "n": len(a),
            "median_abs_error_pct": round(_st.median(a) * 100, 1),
            "median_bias_pct": round(_st.median(errs) * 100, 1),
            "within_15pct": round(100 * sum(1 for e in a if e <= 0.15) / len(a), 1),
            "within_25pct": round(100 * sum(1 for e in a if e <= 0.25) / len(a), 1),
        }

    by_cat: dict[str, list] = {}
    for cat, _ai, _int, err in pairs:
        by_cat.setdefault(cat, []).append(err)

    # Recent half vs older half so the learning trend is visible.
    half = len(pairs) // 2
    return {
        "overall": _stats([p[3] for p in pairs]),
        "older_half": _stats([p[3] for p in pairs[:half]]),
        "recent_half": _stats([p[3] for p in pairs[half:]]),
        "by_category": {
            c: _stats(errs) for c, errs in
            sorted(by_cat.items(), key=lambda kv: -len(kv[1]))
        },
        "calibrated_ratios_in_force": rds.get_calibrated_ratios(),
        "note": (
            "Errors are AI price vs the internal team's price on the same item. "
            "within_15pct is the headline accuracy number."
        ),
    }


@evaluator_router.post("/admin/recalibrate-ratios")
def recalibrate_ratios(_: bool = Depends(verify_admin_key)):
    """Recompute the learned acquisition ratios from the tracker on demand
    (they also refresh automatically every 6h with the reference data)."""
    from greenbay_ai_evaluator.services.reference_data_service import (
        compute_calibrated_ratios,
    )
    return compute_calibrated_ratios()


@evaluator_router.post("/admin/tracker-selftest")
def tracker_selftest(cleanup: bool = True, _: bool = Depends(verify_admin_key)):
    """Write-path health check for the tracker sheet.

    The normal append runs in a background thread and swallows its exception, so
    a broken write (e.g. the service account was downgraded to view-only, or a
    quota/API error) is invisible. This endpoint attempts a REAL append and
    returns the raw exception + the stage it failed at, then removes the probe
    row (unless cleanup=false)."""
    from greenbay_ai_evaluator.services import reference_data_service as rds

    # Surface the service-account email so the operator knows exactly which
    # account must be granted Editor on the sheet.
    sa_email = ""
    try:
        import json as _json
        from pathlib import Path as _Path
        from app.config import get_settings as _gs
        _s = _gs()
        _f = (getattr(_s, "google_sheets_credentials_file", "") or
              getattr(_s, "google_vertex_credentials_file", "") or "")
        if _f and _Path(_f).exists():
            sa_email = _json.loads(_Path(_f).read_text(encoding="utf-8")).get("client_email", "")
    except Exception:  # noqa: BLE001
        pass
    sheet_url = f"https://docs.google.com/spreadsheets/d/{rds.EVAL_TRACKER_SHEET_ID}/edit"

    gc = rds._get_gspread_client()
    if gc is None:
        return {"ok": False, "stage": "client", "error": "no gspread client",
                "service_account": sa_email, "sheet_url": sheet_url}
    try:
        ss = gc.open_by_key(rds.EVAL_TRACKER_SHEET_ID)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "stage": "open", "error": repr(e),
                "service_account": sa_email, "sheet_url": sheet_url}
    try:
        ws = ss.worksheet(rds.EVAL_TRACKER_TAB)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "stage": "worksheet", "error": repr(e),
                "service_account": sa_email, "sheet_url": sheet_url}
    marker = "ZZSELFTEST"
    try:
        ncols = len(ws.row_values(1)) or 5
        row = [marker] + [""] * (max(ncols - 1, 1))
        ws.append_row(row, value_input_option="USER_ENTERED")
    except Exception as e:  # noqa: BLE001
        hint = ""
        if "403" in repr(e) or "permission" in repr(e).lower():
            hint = (f"Grant EDITOR access on the sheet to the service account "
                    f"'{sa_email}'. Open {sheet_url} -> Share -> add/upgrade "
                    f"that account to Editor.")
        return {"ok": False, "stage": "append", "error": repr(e),
                "service_account": sa_email, "sheet_url": sheet_url, "hint": hint}
    deleted = 0
    if cleanup:
        try:
            vals = ws.get_all_values()
            for idx in range(len(vals), 0, -1):
                cells = vals[idx - 1]
                if cells and str(cells[0]).strip() == marker:
                    ws.delete_rows(idx)
                    deleted += 1
        except Exception as e:  # noqa: BLE001
            return {"ok": True, "stage": "append", "cleanup_error": repr(e),
                    "service_account": sa_email}
    return {"ok": True, "stage": "append", "probe_rows_deleted": deleted,
            "service_account": sa_email, "sheet_url": sheet_url}


@evaluator_router.post("/admin/fix-justification-field")
def fix_justification_field(_: bool = Depends(verify_admin_key)):
    """Convert the Airtable 'AI Pricing Justification' column from currency to
    long-text via the Meta API (it silently rejects text while a currency type).
    Renames the old field then creates a fresh multilineText field of the same
    name; rolls the rename back if creation fails. No-op if already text."""
    import requests
    from greenbay_ai_evaluator.services.airtable_service import _get_config, _auth_headers
    from greenbay_ai_evaluator.services import airtable_service as _at
    cfg = _get_config()
    if cfg is None:
        raise HTTPException(status_code=400, detail="Airtable not configured")
    base = cfg["base_id"]
    hdr = _auth_headers(cfg)
    FIELD = "AI Pricing Justification"

    murl = f"https://api.airtable.com/v0/meta/bases/{base}/tables"
    mr = requests.get(murl, headers=hdr, timeout=20)
    if mr.status_code != 200:
        return {"ok": False, "step": "meta", "status": mr.status_code, "body": mr.text[:300]}
    table = next((t for t in mr.json().get("tables", []) if t.get("name") == cfg["table"]), None)
    if not table:
        return {"ok": False, "error": "table not found"}
    tid = table["id"]
    fld = next((f for f in table.get("fields", []) if f.get("name") == FIELD), None)
    if not fld:
        return {"ok": False, "error": f"field {FIELD!r} not found"}
    if fld.get("type") == "multilineText":
        return {"ok": True, "already_text": True}
    fid = fld["id"]

    purl = f"https://api.airtable.com/v0/meta/bases/{base}/tables/{tid}/fields/{fid}"
    legacy = f"{FIELD} (legacy currency)"
    pr = requests.patch(purl, headers=hdr, json={"name": legacy}, timeout=20)
    if pr.status_code != 200:
        return {
            "ok": False, "step": "rename", "status": pr.status_code, "body": pr.text[:300],
            "hint": "Token lacks schema.bases:write — change the field type to 'Long text' "
                    "manually in the Airtable UI instead.",
        }
    curl_ = f"https://api.airtable.com/v0/meta/bases/{base}/tables/{tid}/fields"
    cr = requests.post(curl_, headers=hdr, json={"name": FIELD, "type": "multilineText"}, timeout=20)
    if cr.status_code not in (200, 201):
        requests.patch(purl, headers=hdr, json={"name": FIELD}, timeout=20)  # rollback
        return {"ok": False, "step": "create", "status": cr.status_code, "body": cr.text[:300]}

    _at._known_fields_cache["fields"] = None  # bust schema cache so writer sees new field
    return {"ok": True, "renamed_old_to": legacy, "created": f"{FIELD} (multilineText)"}


@evaluator_router.get("/admin/airtable-debug")
def airtable_debug(n: int = 3, _: bool = Depends(verify_admin_key)):
    """Ground truth: the EXACT schema column names the writer sees, plus which
    fields the most-recent records actually carry. Pinpoints name mismatches /
    silently-dropped columns."""
    from greenbay_ai_evaluator.services.airtable_service import (
        _get_config, _get_known_fields, list_records_paginated,
    )
    cfg = _get_config()
    if cfg is None:
        raise HTTPException(status_code=400, detail="Airtable not configured")
    known = _get_known_fields(cfg, force=True)

    # Field types from the Meta API — a computed/read-only type silently ignores
    # writes even though Airtable returns 200, which looks like an "empty column".
    field_types: dict[str, str] = {}
    try:
        import requests as _rq
        from greenbay_ai_evaluator.services.airtable_service import _auth_headers
        _murl = f"https://api.airtable.com/v0/meta/bases/{cfg['base_id']}/tables"
        _mr = _rq.get(_murl, headers=_auth_headers(cfg), timeout=15)
        if _mr.status_code == 200:
            for t in _mr.json().get("tables", []):
                if t.get("name") == cfg["table"]:
                    for f in t.get("fields", []):
                        field_types[f.get("name", "")] = f.get("type", "?")
    except Exception as _e:  # noqa: BLE001
        field_types = {"_error": str(_e)}

    recs = list_records_paginated(cfg)
    recs_sorted = sorted(
        recs, key=lambda r: (r.get("fields", {}) or {}).get("Date Submitted", ""),
        reverse=True,
    )[: max(1, min(n, 10))]
    return {
        "known_fields": sorted(known) if known else None,
        "field_types": field_types,
        "total_rows": len(recs),
        "recent": [
            {
                "id": r["id"],
                "date": (r.get("fields", {}) or {}).get("Date Submitted", ""),
                "product": (r.get("fields", {}) or {}).get("Product Name", ""),
                "asking_price": (r.get("fields", {}) or {}).get("Customer Asking Price (KES)"),
                "vertex_price": (r.get("fields", {}) or {}).get("Vertex AI Price (KES)"),
                "justification": (r.get("fields", {}) or {}).get("AI Pricing Justification"),
                "notes": (r.get("fields", {}) or {}).get("Notes"),
                "fields_present": sorted((r.get("fields", {}) or {}).keys()),
            }
            for r in recs_sorted
        ],
    }


@evaluator_router.post("/admin/delete-eval-record")
def delete_eval_record(ref: str, _: bool = Depends(verify_admin_key)):
    """Delete an evaluation everywhere it was mirrored — the Airtable row and any
    tracker-sheet rows whose Notes carry 'Ref: <ref8>'. Used to remove test/probe
    rows. Idempotent (safe if already gone)."""
    from greenbay_ai_evaluator.services.airtable_service import (
        find_record_by_ref, delete_record_by_id,
    )
    from greenbay_ai_evaluator.services.reference_data_service import (
        delete_tracker_rows_by_ref,
    )
    ref8 = (ref or "").strip()[:8]
    out = {"ref": ref8, "airtable_deleted": False, "sheet_rows_deleted": 0}
    rec = find_record_by_ref(ref8)
    if rec:
        out["airtable_deleted"] = delete_record_by_id(rec["id"])
    out["sheet_rows_deleted"] = delete_tracker_rows_by_ref(ref8)
    return out


@evaluator_router.get("/admin/contact-data-stats")
def contact_data_stats(db: Session = Depends(get_db), _: bool = Depends(verify_readonly_or_admin_key)):
    """Read-only: do stored sessions actually carry seller name/phone? Confirms
    whether historical name/phone is recoverable for an Airtable backfill, and
    whether recent (post-wiring) evaluations are capturing it."""
    total = db.query(ValuationSession).count()

    def _nonempty(col) -> int:
        return db.query(ValuationSession).filter(col.isnot(None), col != "").count()

    recent = (
        db.query(ValuationSession)
        .order_by(ValuationSession.created_at.desc())
        .limit(8)
        .all()
    )
    return {
        "total_sessions": total,
        "with_name": _nonempty(ValuationSession.seller_name),
        "with_phone": _nonempty(ValuationSession.seller_phone),
        "recent": [
            {
                "id": str(s.id)[:8],
                "created_at": str(getattr(s, "created_at", "")),
                "has_name": bool((s.seller_name or "").strip()),
                "has_phone": bool((s.seller_phone or "").strip()),
            }
            for s in recent
        ],
    }


@evaluator_router.get("/admin/airtable-audit")
def airtable_audit(samples: int = 15, _: bool = Depends(verify_readonly_or_admin_key)):
    """Read-only deep audit of the live Airtable base. Reports total rows, the
    empty-cell count per important column, and (the key one) the rows that HAVE a
    Model Number but are MISSING a New Price — so we can see exactly what's left."""
    from greenbay_ai_evaluator.services.airtable_service import (
        _get_config, list_records_paginated,
    )
    cfg = _get_config()
    if cfg is None:
        raise HTTPException(status_code=400, detail="Airtable not configured")

    total = 0
    empties = {c: 0 for c in _AUDIT_COLS}
    missing_np_count = 0
    missing_np_models: list[dict] = []
    for rec in list_records_paginated(cfg, fields=_AUDIT_COLS):
        f = rec.get("fields", {}) or {}
        total += 1
        for c in _AUDIT_COLS:
            if _at_empty(f.get(c)):
                empties[c] += 1
        model = f.get("Model Number")
        if model and str(model).strip() and _at_empty(f.get("New Price (Estimate)")):
            missing_np_count += 1
            if len(missing_np_models) < samples:
                missing_np_models.append({
                    "id": rec["id"],
                    "brand": f.get("Brand", ""),
                    "model": model,
                    "category": f.get("Category", ""),
                    "ai_price": f.get("AI Evaluated Price (KES)"),
                })

    return {
        "total_rows": total,
        "empty_counts": empties,
        "missing_new_price_with_model": {
            "count": missing_np_count,
            "note": "Rows that have a Model Number but no New Price — fixable via "
                    "POST /admin/airtable-fill-newprice",
            "samples": missing_np_models,
        },
    }


# ---------------------------------------------------------------------------
# Airtable: fill MISSING New Price on rows that have a model number
# ---------------------------------------------------------------------------
_fill_np_state: dict[str, Any] = {"running": False, "started_at": None, "progress": {}}


def _run_fill_newprice_job(limit: int) -> None:
    """Fill empty 'New Price (Estimate)' on Airtable rows that have a model:
    reuse another row of the same model that already has a price (free), else a
    Gemini grounded search. One lookup per distinct model."""
    from greenbay_ai_evaluator.services.airtable_service import (
        _get_config, list_records_paginated, patch_record_by_id,
    )
    from greenbay_ai_evaluator.services.reference_data_service import (
        _airtable_new_price_for, _gemini_new_price,
    )
    cfg = _get_config()
    prog = {"targets": 0, "done": 0, "filled": 0, "from_airtable": 0,
            "from_gemini": 0, "not_found": 0}
    _fill_np_state["progress"] = prog
    if cfg is None:
        prog["error"] = "Airtable not configured"
        return

    rows = list_records_paginated(
        cfg, fields=["Model Number", "Brand", "Category", "New Price (Estimate)"],
    )
    targets = [
        r for r in rows
        if str((r.get("fields", {}) or {}).get("Model Number", "")).strip()
        and _at_empty((r.get("fields", {}) or {}).get("New Price (Estimate)"))
    ]
    prog["targets"] = len(targets)
    cache: dict[str, float] = {}
    calls = 0
    for r in targets:
        f = r.get("fields", {}) or {}
        model = str(f.get("Model Number", "")).strip()
        brand = str(f.get("Brand", "")).strip()
        category = str(f.get("Category", "")).strip()
        key = model.lower()
        if key in cache:
            price = cache[key]
            src = "cache"
        else:
            price = _airtable_new_price_for(model)
            src = "airtable" if price else ""
            if not price and calls < limit:
                calls += 1
                price = _gemini_new_price(brand or model, model, category)
                src = "gemini" if price else ""
            cache[key] = price or 0.0
        prog["done"] += 1
        if price and price > 0:
            if patch_record_by_id(r["id"], {"New Price (Estimate)": round(price)}):
                prog["filled"] += 1
                if src == "airtable":
                    prog["from_airtable"] += 1
                elif src == "gemini":
                    prog["from_gemini"] += 1
        else:
            prog["not_found"] += 1
        # Space out writes to stay well under Airtable's 5 req/s limit.
        time.sleep(0.22)


@evaluator_router.post("/admin/airtable-fill-newprice")
def airtable_fill_newprice(
    dry_run: bool = True, limit: int = 1000, _: bool = Depends(verify_admin_key),
):
    """Fill empty New Price on Airtable rows that have a Model Number.
    dry_run=true -> count targets only. dry_run=false -> BACKGROUND fill job."""
    from greenbay_ai_evaluator.services.airtable_service import (
        _get_config, list_records_paginated,
    )
    cfg = _get_config()
    if cfg is None:
        raise HTTPException(status_code=400, detail="Airtable not configured")
    if dry_run:
        rows = list_records_paginated(
            cfg, fields=["Model Number", "New Price (Estimate)"],
        )
        targets = [
            r for r in rows
            if str((r.get("fields", {}) or {}).get("Model Number", "")).strip()
            and _at_empty((r.get("fields", {}) or {}).get("New Price (Estimate)"))
        ]
        return {"dry_run": True, "rows_total": len(rows),
                "rows_with_model_missing_newprice": len(targets)}
    if _fill_np_state.get("running"):
        return {"started": False, "reason": "already running",
                "progress": _fill_np_state.get("progress", {})}

    import threading
    from datetime import datetime as _dt
    _fill_np_state["running"] = True
    _fill_np_state["started_at"] = _dt.utcnow().isoformat()

    def _job():
        try:
            _run_fill_newprice_job(limit)
        finally:
            _fill_np_state["running"] = False

    threading.Thread(target=_job, daemon=True).start()
    return {"started": True, "note": "Background job launched. GET this path for progress."}


@evaluator_router.get("/admin/airtable-fill-newprice")
def airtable_fill_newprice_status(_: bool = Depends(verify_admin_key)):
    return {
        "running": _fill_np_state.get("running"),
        "started_at": _fill_np_state.get("started_at"),
        "progress": _fill_np_state.get("progress", {}),
    }


# ---------------------------------------------------------------------------
# Airtable: backfill the 'AI Pricing Justification' column (now Long text)
# ---------------------------------------------------------------------------
# The live, evidence-rich justification (with Gemini source URLs) is generated at
# evaluation time and was never persisted to the DB, so historical rows cannot be
# reconstructed byte-for-byte. This backfill does the next best thing:
#   1. If my earlier Notes-fallback stashed the real compact justification into
#      the Notes column ("... || JUSTIFICATION: <text>"), recover that text and
#      move it into the proper (now text) column, then clean the Notes suffix.
#   2. Otherwise compose an accurate pricing rationale from the row's OWN stored
#      numbers (new price, AI offer, condition, age, asking/vertex, decision).
# Rows that already have a non-empty justification are skipped.
_JUSTIF_MARKER = " || JUSTIFICATION: "
_backfill_justif_state: dict[str, Any] = {"running": False, "started_at": None, "progress": {}}

_JUSTIF_COLS = [
    "Brand", "Model Number", "Category", "Condition", "Age (Years)",
    "AI Evaluated Price (KES)", "New Price (Estimate)", "Vertex AI Price (KES)",
    "Customer Asking Price (KES)", "Currency", "Evaluation Status",
    "AI Pricing Justification", "Notes",
]


def _num(v) -> Optional[float]:
    try:
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _compose_justification_from_row(f: dict) -> str:
    """Build a truthful pricing rationale from a row's stored numbers."""
    cur = (f.get("Currency") or "KES").strip() or "KES"
    parts: list[str] = ["PRICING SUMMARY (backfilled from stored record)"]
    desc = " ".join(
        str(f.get(k, "")).strip()
        for k in ("Brand", "Model Number", "Category")
        if str(f.get(k, "")).strip()
    )
    if desc:
        parts.append(f"Item: {desc}")
    age = f.get("Age (Years)")
    if age not in (None, "", 0):
        parts.append(f"Age: {age} yr")
    cond = str(f.get("Condition", "")).strip()
    if cond:
        parts.append(f"Condition: {cond}")
    newp = _num(f.get("New Price (Estimate)"))
    ai = _num(f.get("AI Evaluated Price (KES)"))
    if newp:
        parts.append(f"New price (estimate): {cur} {newp:,.0f}")
    if ai:
        parts.append(f"AI trade-in offer: {cur} {ai:,.0f}")
    if newp and ai and newp > 0:
        parts.append(f"Offer is {ai / newp * 100:.0f}% of the new price.")
    ask = _num(f.get("Customer Asking Price (KES)"))
    if ask:
        parts.append(f"Customer asking: {cur} {ask:,.0f}")
    vx = _num(f.get("Vertex AI Price (KES)"))
    if vx:
        parts.append(f"Vertex AI cross-check: {cur} {vx:,.0f}")
    status = str(f.get("Evaluation Status", "")).strip()
    if status:
        parts.append(f"Decision: {status}")
    parts.append(
        "Note: original live market-source URLs were not stored for historical "
        "rows; new evaluations now capture the full evidence-rich justification "
        "automatically."
    )
    return "\n".join(parts)


def _run_backfill_justif_job(limit: int, force: bool) -> None:
    from greenbay_ai_evaluator.services.airtable_service import (
        _get_config, list_records_paginated, patch_record_by_id,
    )
    cfg = _get_config()
    prog = {"rows": 0, "targets": 0, "done": 0, "from_notes": 0,
            "composed": 0, "notes_cleaned": 0, "skipped": 0, "errors": 0}
    _backfill_justif_state["progress"] = prog
    if cfg is None:
        prog["error"] = "Airtable not configured"
        return

    rows = list_records_paginated(cfg, fields=_JUSTIF_COLS)
    prog["rows"] = len(rows)
    done = 0
    for r in rows:
        f = r.get("fields", {}) or {}
        existing = str(f.get("AI Pricing Justification", "") or "").strip()
        if existing and not force:
            prog["skipped"] += 1
            continue
        notes = str(f.get("Notes", "") or "")
        patch: dict[str, Any] = {}
        if _JUSTIF_MARKER in notes:
            head, _, tail = notes.partition(_JUSTIF_MARKER)
            recovered = tail.strip()
            if recovered:
                patch["AI Pricing Justification"] = recovered[:10000]
                patch["Notes"] = head.strip(" |")[:2000]
                prog["from_notes"] += 1
                prog["notes_cleaned"] += 1
        if "AI Pricing Justification" not in patch:
            composed = _compose_justification_from_row(f)
            # Only compose when we have at least a price to anchor on.
            if _num(f.get("New Price (Estimate)")) or _num(f.get("AI Evaluated Price (KES)")):
                patch["AI Pricing Justification"] = composed[:10000]
                prog["composed"] += 1
            else:
                prog["skipped"] += 1
                continue
        prog["targets"] += 1
        if done >= limit:
            continue
        done += 1
        try:
            if patch_record_by_id(r["id"], patch):
                prog["done"] += 1
            else:
                prog["errors"] += 1
        except Exception:  # noqa: BLE001
            prog["errors"] += 1
        # Stay under Airtable's 5 req/s limit so patches don't 429 silently.
        time.sleep(0.22)


@evaluator_router.post("/admin/backfill-justification")
def backfill_justification(
    dry_run: bool = True,
    limit: int = 2000,
    force: bool = False,
    _: bool = Depends(verify_admin_key),
):
    """Backfill the 'AI Pricing Justification' column on historical Airtable rows.

    dry_run=true  -> count what would change (no writes).
    dry_run=false -> BACKGROUND job; GET this path for live progress.
    force=true    -> also rewrite rows that already have a justification.
    """
    from greenbay_ai_evaluator.services.airtable_service import (
        _get_config, list_records_paginated, _get_known_fields,
    )
    cfg = _get_config()
    if cfg is None:
        raise HTTPException(status_code=400, detail="Airtable not configured")

    # Refresh schema cache so the writer sees the now-text column type.
    try:
        _get_known_fields(cfg, force=True)
    except Exception:  # noqa: BLE001
        pass

    if dry_run:
        rows = list_records_paginated(cfg, fields=_JUSTIF_COLS)
        from_notes = composed = skipped = 0
        for r in rows:
            f = r.get("fields", {}) or {}
            existing = str(f.get("AI Pricing Justification", "") or "").strip()
            if existing and not force:
                skipped += 1
                continue
            if _JUSTIF_MARKER in str(f.get("Notes", "") or ""):
                from_notes += 1
            elif _num(f.get("New Price (Estimate)")) or _num(f.get("AI Evaluated Price (KES)")):
                composed += 1
            else:
                skipped += 1
        return {
            "dry_run": True, "rows_total": len(rows),
            "would_recover_from_notes": from_notes,
            "would_compose_from_numbers": composed,
            "would_skip": skipped,
        }

    if _backfill_justif_state.get("running"):
        return {"started": False, "reason": "already running",
                "progress": _backfill_justif_state.get("progress", {})}

    import threading
    from datetime import datetime as _dt
    _backfill_justif_state["running"] = True
    _backfill_justif_state["started_at"] = _dt.utcnow().isoformat()

    def _job():
        try:
            _run_backfill_justif_job(limit, force)
        finally:
            _backfill_justif_state["running"] = False

    threading.Thread(target=_job, daemon=True).start()
    return {"started": True, "note": "Background job launched. GET this path for progress."}


@evaluator_router.get("/admin/backfill-justification")
def backfill_justification_status(_: bool = Depends(verify_admin_key)):
    return {
        "running": _backfill_justif_state.get("running"),
        "started_at": _backfill_justif_state.get("started_at"),
        "progress": _backfill_justif_state.get("progress", {}),
    }


# ---------------------------------------------------------------------------
# Gemini re-pricing pass — retro-fill REAL historical "New Price (Estimate)"
# ---------------------------------------------------------------------------
# Legacy sessions stored a hallucinated category default (45000/65000) as the
# new price. Now that Gemini grounding works, re-query each UNIQUE model once
# and backfill the real launch price into Airtable + the DB. De-duping by model
# keeps it to ~1 paid Gemini call per distinct model.
_reprice_state: dict[str, Any] = {"running": False, "started_at": None, "progress": {}}


def _distinct_models_to_reprice(db: Session, since_dt, limit: int) -> list[dict]:
    """Distinct (brand, model, category, size, country) needing a real price."""
    rows = (
        db.query(
            ValuationSession.brand,
            ValuationSession.model,
            ValuationSession.category,
            ValuationSession.size_value,
            ValuationSession.size_unit,
            ValuationSession.country,
        )
        .filter(
            ValuationSession.created_at >= since_dt,
            ValuationSession.model.isnot(None),
            ValuationSession.model != "",
        )
        .distinct()
        .all()
    )
    seen: set[str] = set()
    out: list[dict] = []
    for r in rows:
        key = (r.model or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({
            "brand": r.brand or "",
            "model": r.model or "",
            "category": r.category or "",
            "size_value": r.size_value,
            "size_unit": r.size_unit,
            "country": r.country or "KE",
        })
        if len(out) >= limit:
            break
    return out


def _run_reprice_job(models: list[dict], since: str, update_db: bool) -> None:
    """Background worker: 1 Gemini call per model, patch Airtable + DB."""
    try:
        _run_reprice_job_inner(models, since, update_db)
    finally:
        # Always clear the flag, even if setup/imports raise — otherwise a single
        # crash would block every future run until a restart.
        _reprice_state["running"] = False
        logger.info("Gemini reprice: worker exited, running flag cleared")


def _run_reprice_job_inner(models: list[dict], since: str, update_db: bool) -> None:
    from greenbay_ai_evaluator.services.market_price_service import gemini_price_research
    from greenbay_ai_evaluator.services.airtable_service import (
        list_records_by_model, patch_record_by_id,
    )
    from app.database.db import SessionLocal

    prog = {"total": len(models), "done": 0, "repriced": 0, "not_found": 0,
            "rows_patched": 0, "errors": 0}
    _reprice_state["progress"] = prog
    for m in models:
        try:
            res = gemini_price_research(
                brand=m["brand"], model=m["model"], category=m["category"],
                country=m["country"],
                size_value=m["size_value"], size_unit=m["size_unit"],
            )
            price = float(res.launch_price) if res and res.launch_price else 0.0
            if price > 0:
                prog["repriced"] += 1
                # Patch every Airtable row for this model.
                for rec in list_records_by_model(m["model"]):
                    if patch_record_by_id(rec["id"], {"New Price (Estimate)": price}):
                        prog["rows_patched"] += 1
                # Update the stored retail_price so future patches/dashboards
                # reflect the real new price (does NOT recompute past offers).
                if update_db:
                    db = SessionLocal()
                    try:
                        (db.query(ValuationSession)
                            .filter(ValuationSession.model == m["model"])
                            .update({ValuationSession.retail_price: price},
                                    synchronize_session=False))
                        db.commit()
                    finally:
                        db.close()
            else:
                prog["not_found"] += 1
        except Exception as e:  # noqa: BLE001
            prog["errors"] += 1
            logger.warning(f"reprice {m.get('model')}: {e}")
        finally:
            prog["done"] += 1
            if prog["done"] % 5 == 0 or prog["done"] == prog["total"]:
                logger.info(
                    f"Gemini reprice: {prog['done']}/{prog['total']} "
                    f"repriced={prog['repriced']} rows={prog['rows_patched']} "
                    f"not_found={prog['not_found']} errors={prog['errors']}"
                )
    logger.info(f"Gemini reprice DONE: {prog}")


@evaluator_router.post("/admin/reprice-historical")
def reprice_historical(
    since: str = "2026-01-01",
    dry_run: bool = True,
    limit: int = 500,
    update_db: bool = True,
    db: Session = Depends(get_db),
    _: bool = Depends(verify_admin_key),
):
    """Re-query Gemini once per UNIQUE historical model and backfill the REAL
    'New Price (Estimate)' into Airtable (and the stored retail_price).

    dry_run=true  -> no Gemini calls; returns the unique-model list + est. cost.
    dry_run=false -> launches a BACKGROUND job (avoids gateway timeouts) and
                     returns immediately; watch progress via GET the same path.
    """
    from datetime import datetime as _dt
    try:
        since_dt = _dt.fromisoformat(since)
    except ValueError:
        raise HTTPException(status_code=400, detail="since must be YYYY-MM-DD")

    models = _distinct_models_to_reprice(db, since_dt, max(1, min(limit, 2000)))

    if dry_run:
        return {
            "dry_run": True, "since": since,
            "unique_models": len(models),
            "estimated_gemini_calls": len(models),
            "sample": [
                {"brand": m["brand"], "model": m["model"], "category": m["category"]}
                for m in models[:15]
            ],
            "note": "Run with dry_run=false to launch the background re-pricing job.",
        }

    if _reprice_state["running"]:
        return {"started": False, "reason": "already running",
                "progress": _reprice_state.get("progress", {})}

    import threading
    from datetime import datetime as _dt2
    _reprice_state["running"] = True
    _reprice_state["started_at"] = _dt2.utcnow().isoformat()
    threading.Thread(
        target=_run_reprice_job, args=(models, since, update_db), daemon=True
    ).start()
    return {
        "started": True, "since": since, "unique_models": len(models),
        "note": "Background job launched. GET this endpoint to see progress.",
    }


@evaluator_router.post("/admin/sync-internal-prices")
def sync_internal_prices(_: bool = Depends(verify_admin_key)):
    """Pull the 'Internal Team Price' column from the AI Evaluation & Pricing
    Tracker sheet into the AI-vs-human monitoring panel (idempotent).

    These prices are tagged and are NEVER used by the pricing engine — they only
    populate the dashboard accuracy comparison."""
    from greenbay_ai_evaluator.services.reference_data_service import (
        sync_internal_prices_from_sheet,
    )
    return sync_internal_prices_from_sheet()


@evaluator_router.post("/admin/backfill-sheet-newprice")
def backfill_sheet_newprice(
    dry_run: bool = True,
    limit: int = 1000,
    force: bool = False,
    _: bool = Depends(verify_admin_key),
):
    """Backfill the tracker sheet's 'New price (estimate)' column with the right
    new price (Airtable guide first, then Gemini), mirroring the Airtable data.

    dry_run=true  -> preview counts (no Gemini calls, no writes).
    dry_run=false -> BACKGROUND job: resolves each unique item + writes the column.
    force=true    -> also OVERWRITE existing numbers (the early values were wrong).
    """
    from greenbay_ai_evaluator.services.reference_data_service import (
        backfill_sheet_new_prices, _sheet_backfill_state,
    )
    if dry_run:
        return backfill_sheet_new_prices(dry_run=True, limit=limit, force=force)
    if _sheet_backfill_state.get("running"):
        return {"started": False, "reason": "already running",
                "progress": _sheet_backfill_state.get("progress", {})}

    import threading
    from datetime import datetime as _dt
    _sheet_backfill_state["running"] = True
    _sheet_backfill_state["started_at"] = _dt.utcnow().isoformat()

    def _job():
        try:
            backfill_sheet_new_prices(dry_run=False, limit=limit, force=force)
        finally:
            _sheet_backfill_state["running"] = False

    threading.Thread(target=_job, daemon=True).start()
    return {"started": True, "force": force,
            "note": "Background job launched. GET this path for progress."}


@evaluator_router.get("/admin/backfill-sheet-newprice")
def backfill_sheet_newprice_status(_: bool = Depends(verify_admin_key)):
    from greenbay_ai_evaluator.services.reference_data_service import _sheet_backfill_state
    return {
        "running": _sheet_backfill_state.get("running"),
        "started_at": _sheet_backfill_state.get("started_at"),
        "progress": _sheet_backfill_state.get("progress", {}),
    }


@evaluator_router.get("/admin/reprice-historical")
def reprice_historical_status(_: bool = Depends(verify_admin_key)):
    """Progress of the most recent / running Gemini re-pricing job."""
    return {
        "running": _reprice_state["running"],
        "started_at": _reprice_state["started_at"],
        "progress": _reprice_state.get("progress", {}),
    }


# ---------------------------------------------------------------------------
# Backfill tracker-sheet rows that are missing entirely (Airtable -> sheet).
# Needed after the Jun-8 -> Jul-12 window where the service account had lost
# Editor access: every evaluation landed in Airtable but none reached the sheet.
# ---------------------------------------------------------------------------
_sheet_missing_state: dict = {"running": False, "started_at": None, "progress": {}}


def _backfill_sheet_missing(dry_run: bool) -> dict:
    """Mirror Airtable evaluations that never made it into the tracker sheet.

    Dedupe key: the 'Ref: <id8>' marker that both the Airtable Notes and the
    sheet Notes column carry. Records without a parsable ref are skipped
    (cannot be de-duplicated safely). Idempotent."""
    import re as _re2
    from greenbay_ai_evaluator.services import reference_data_service as rds
    from greenbay_ai_evaluator.services.airtable_service import (
        _get_config, list_records_paginated,
    )

    prog = {"sheet_refs": 0, "airtable_rows": 0, "missing": 0,
            "appended": 0, "no_ref": 0, "errors": 0, "dry_run": dry_run}
    _sheet_missing_state["progress"] = prog

    ref_re = _re2.compile(r"Ref:\s*([0-9a-fA-F]{8})")

    # 1. Refs already present in the sheet.
    gc = rds._get_gspread_client()
    if gc is None:
        prog["error"] = "no gspread client"
        return prog
    ws = gc.open_by_key(rds.EVAL_TRACKER_SHEET_ID).worksheet(rds.EVAL_TRACKER_TAB)
    sheet_refs: set[str] = set()
    for row in ws.get_all_values():
        for cell in row:
            m = ref_re.search(str(cell))
            if m:
                sheet_refs.add(m.group(1).lower())
    prog["sheet_refs"] = len(sheet_refs)

    # 2. All Airtable evaluations.
    cfg = _get_config()
    if cfg is None:
        prog["error"] = "Airtable not configured"
        return prog
    fields = ["Product Name", "Model Number", "Condition", "Age (Years)",
              "New Price (Estimate)", "AI Evaluated Price (KES)",
              "Customer Asking Price (KES)", "Evaluation Status", "Notes",
              "Date Submitted"]
    records = list_records_paginated(cfg, fields=fields)
    prog["airtable_rows"] = len(records)

    # 3. Append the ones the sheet is missing (oldest first, matching sheet order).
    def _sub_date(rec):
        return str(rec.get("fields", {}).get("Date Submitted", ""))

    for rec in sorted(records, key=_sub_date):
        f = rec.get("fields", {})
        m = ref_re.search(str(f.get("Notes", "")))
        if not m:
            prog["no_ref"] += 1
            continue
        ref8 = m.group(1).lower()
        if ref8 in sheet_refs:
            continue
        prog["missing"] += 1
        if dry_run:
            continue
        # Text, day first, on the Nairobi day (rds.sheet_date_cell); a
        # record with no date gets today, as before.
        date_str = None
        raw_date = str(f.get("Date Submitted", "") or "").strip()
        if raw_date:
            date_str = rds.sheet_date_cell(raw_date)
        ok = rds.append_tracker_row(
            item=str(f.get("Product Name", "") or ""),
            model=str(f.get("Model Number", "") or ""),
            new_price=f.get("New Price (Estimate)"),
            ai_price=f.get("AI Evaluated Price (KES)"),
            customer_price=f.get("Customer Asking Price (KES)"),
            condition=str(f.get("Condition", "") or ""),
            age=str(f.get("Age (Years)", "") or ""),
            status=str(f.get("Evaluation Status", "") or "Pending"),
            notes=f"Ref: {ref8} (backfilled from Airtable)",
            date_str=date_str,
        )
        if ok:
            prog["appended"] += 1
            sheet_refs.add(ref8)
        else:
            prog["errors"] += 1
        time.sleep(1.2)  # Sheets write quota: 60 req/min
    return prog


@evaluator_router.post("/admin/backfill-sheet-missing")
def backfill_sheet_missing(
    dry_run: bool = True, _: bool = Depends(verify_admin_key),
):
    """Backfill whole tracker-sheet rows from Airtable (see _backfill_sheet_missing).

    dry_run=true  -> counts only. dry_run=false -> background append job."""
    if dry_run:
        return _backfill_sheet_missing(dry_run=True)
    if _sheet_missing_state.get("running"):
        return {"started": False, "reason": "already running",
                "progress": _sheet_missing_state.get("progress", {})}
    import threading
    from datetime import datetime as _dt
    _sheet_missing_state["running"] = True
    _sheet_missing_state["started_at"] = _dt.utcnow().isoformat()

    def _job():
        try:
            _backfill_sheet_missing(dry_run=False)
        except Exception as e:  # noqa: BLE001
            _sheet_missing_state.setdefault("progress", {})["error"] = str(e)
            logger.error(f"backfill-sheet-missing job failed: {e}")
        finally:
            _sheet_missing_state["running"] = False

    threading.Thread(target=_job, daemon=True).start()
    return {"started": True, "note": "Background job launched. GET this path for progress."}


def _tracker_date_cell(raw: str) -> str:
    """The tracker Date cell for an Airtable "Date Submitted" value, or ""
    when there is none to read (the repair pass then leaves the cell alone)."""
    from greenbay_ai_evaluator.services import reference_data_service as rds
    s = str(raw or "").strip()
    if not s:
        return ""
    try:
        datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return rds.sheet_date_cell(s)


@evaluator_router.get("/admin/backfill-sheet-missing")
def backfill_sheet_missing_status(_: bool = Depends(verify_admin_key)):
    return {
        "running": _sheet_missing_state.get("running"),
        "started_at": _sheet_missing_state.get("started_at"),
        "progress": _sheet_missing_state.get("progress", {}),
    }


# ---------------------------------------------------------------------------
# Data hygiene (Jul 2026):
#   POST /admin/purge-test-records — remove ZZ smoke/diag probe rows everywhere
#   POST /admin/sheet-repair       — fix missing dates + glance summaries
# ---------------------------------------------------------------------------
def _test_row_pattern():
    from greenbay_ai_evaluator.services.reference_data_service import (
        TEST_ROW_PATTERN,
    )
    return TEST_ROW_PATTERN


@evaluator_router.post("/admin/purge-test-records")
def purge_test_records(dry_run: bool = True, _: bool = Depends(verify_admin_key)):
    """Remove CI smoke/diagnostic probe rows (ZZSMOKE / ZZDIAG / ZZTEST /
    ZZ PROBE) from BOTH Airtable and the tracker sheet.

    These rows are created by the post-deploy smoke test and admin self-tests;
    cleanup normally deletes them immediately, but a failed cleanup (transient
    network error mid-deploy) leaves them behind — they show up as repeated
    entries with no images. Idempotent."""
    pat = _test_row_pattern()
    from greenbay_ai_evaluator.services.airtable_service import (
        _get_config, list_records_paginated, delete_record_by_id,
    )
    from greenbay_ai_evaluator.services import reference_data_service as rds

    out: dict[str, Any] = {"dry_run": dry_run, "airtable_matched": 0,
                           "airtable_deleted": 0, "sheet_matched": 0,
                           "sheet_deleted": 0, "errors": []}

    cfg = _get_config()
    if cfg:
        recs = list_records_paginated(
            cfg, fields=["Product Name", "Model Number", "Customer Name"],
        )
        for r in recs:
            f = r.get("fields", {}) or {}
            blob = " ".join(
                str(f.get(k, "")) for k in
                ("Product Name", "Model Number", "Customer Name")
            )
            if pat.search(blob):
                out["airtable_matched"] += 1
                if not dry_run:
                    if delete_record_by_id(r["id"]):
                        out["airtable_deleted"] += 1
                    time.sleep(0.25)

    gc = rds._get_gspread_client()
    if gc:
        try:
            ws = gc.open_by_key(rds.EVAL_TRACKER_SHEET_ID).worksheet(rds.EVAL_TRACKER_TAB)
            values = ws.get_all_values()
            hidx, _cmap = rds._find_header_index(values, require_internal=False)
            to_delete = [
                i + 1 for i, row in enumerate(values)
                if i > hidx and pat.search(" ".join(str(c) for c in row))
            ]
            out["sheet_matched"] = len(to_delete)
            if not dry_run:
                # Bottom-up so earlier deletions don't shift later row numbers.
                for rownum in sorted(to_delete, reverse=True):
                    try:
                        ws.delete_rows(rownum)
                        out["sheet_deleted"] += 1
                        time.sleep(1.1)  # Sheets write quota
                    except Exception as e:  # noqa: BLE001
                        out["errors"].append(f"sheet row {rownum}: {e}")
        except Exception as e:  # noqa: BLE001
            out["errors"].append(f"sheet: {e}")

    # Partner ledger rows (credits, their audit trail, funnel counts) that
    # belong to test evaluations, so a deploy check's swap leaves nothing in
    # a partner's numbers.
    try:
        from greenbay_ai_evaluator.partners.cleanup import purge_partner_test_rows

        out["partner"] = purge_partner_test_rows(pat, dry_run=dry_run)
    except Exception as e:  # noqa: BLE001
        out["errors"].append(f"partner: {e}")
    return out


_sheet_repair_state: dict = {"running": False, "started_at": None, "progress": {}}


def _sheet_repair(dry_run: bool) -> dict:
    """Repair the tracker sheet using Airtable as the source of truth:

    1. Rows backfilled without a date get their date from 'Date Submitted'.
    2. Notes/Rationale cells that lack the at-a-glance SUMMARY get one composed
       from the Airtable record (offer, new price, status) + best source link
       extracted from the stored justification. The 'Ref:' marker is preserved.
    3. Airtable justifications that don't start with SUMMARY get the summary +
       best link prepended, so the cell is readable at a glance.
    """
    import re as _rx
    from gspread import Cell
    from greenbay_ai_evaluator.services import reference_data_service as rds
    from greenbay_ai_evaluator.services.airtable_service import (
        _get_config, list_records_paginated, patch_record_by_id,
    )

    prog: dict[str, Any] = {
        "dry_run": dry_run, "dates_fixed": 0, "notes_summarized": 0,
        "rationale_filled": 0, "airtable_justif_summarized": 0,
        "skipped_no_ref": 0, "errors": [], "diag": {},
    }
    _sheet_repair_state["progress"] = prog
    ref_re = _rx.compile(r"Ref:\s*([0-9a-fA-F]{8})")

    cfg = _get_config()
    gc = rds._get_gspread_client()
    if cfg is None or gc is None:
        prog["errors"].append("Airtable or gspread not configured")
        return prog

    fields = ["Product Name", "Model Number", "Notes", "Date Submitted",
              "AI Evaluated Price (KES)", "New Price (Estimate)",
              "Evaluation Status", "Currency", "AI Pricing Justification"]
    records = list_records_paginated(cfg, fields=fields)
    by_ref: dict[str, dict] = {}
    for r in records:
        m = ref_re.search(str((r.get("fields") or {}).get("Notes", "")))
        if m:
            by_ref[m.group(1).lower()] = r

    def _summary_for(f: dict) -> tuple[str, str]:
        """(one-line summary, best source url) from an Airtable record."""
        cur = str(f.get("Currency") or "KES")
        summary = _glance_summary(
            offer=f.get("AI Evaluated Price (KES)"),
            new_price=f.get("New Price (Estimate)"),
            new_verified=None,
            confidence=None,
            decision=str(f.get("Evaluation Status") or ""),
            currency=cur,
        )
        best = _best_source_url(_extract_urls(str(f.get("AI Pricing Justification") or "")))
        return summary, best

    # ---- Sheet pass -------------------------------------------------------
    try:
        ws = gc.open_by_key(rds.EVAL_TRACKER_SHEET_ID).worksheet(rds.EVAL_TRACKER_TAB)
        values = ws.get_all_values()
        hidx, cmap = rds._find_header_index(values, require_internal=False)
        prog["diag"] = {"header_row": hidx, "cmap": cmap,
                        "header": values[hidx] if hidx >= 0 else []}
        if hidx < 0:
            prog["errors"].append("sheet header not found")
            return prog

        di, ni, ri = cmap.get("date"), cmap.get("notes"), cmap.get("rationale")
        updates: list[Cell] = []
        for i, row in enumerate(values):
            if i <= hidx:
                continue
            ref = None
            for c in row:
                m = ref_re.search(str(c))
                if m:
                    ref = m.group(1).lower()
                    break
            if not ref or ref not in by_ref:
                if any(str(c).strip() for c in row):
                    prog["skipped_no_ref"] += 1
                continue
            f = by_ref[ref].get("fields", {}) or {}
            summary, best = _summary_for(f)

            # 1. Missing date -> from Date Submitted
            if di is not None:
                cur_date = row[di] if di < len(row) else ""
                if not str(cur_date).strip():
                    raw = str(f.get("Date Submitted", "") or "").strip()
                    # Text, day first, on the Nairobi day: written as a bare
                    # DD/MM/YYYY with USER_ENTERED, the month-first sheet
                    # swapped every day of 12 or under.
                    d = _tracker_date_cell(raw)
                    if d:
                        prog["dates_fixed"] += 1
                        if not dry_run:
                            updates.append(Cell(i + 1, di + 1, d))

            # 2. Notes without SUMMARY -> summary | Ref | Src. Ref precedes the
            # (potentially very long) source URL so truncation can never cut
            # off the dedupe/cleanup marker. Machine notes only: a cell that
            # already has content but no Ref would have been skipped above.
            if ni is not None:
                cur_note = str(row[ni] if ni < len(row) else "")
                if "SUMMARY:" not in cur_note:
                    parts = [summary, f"Ref: {ref}"]
                    if best:
                        parts.append(f"Src: {best}")
                    prog["notes_summarized"] += 1
                    if not dry_run:
                        updates.append(Cell(i + 1, ni + 1, " | ".join(parts)[:900]))

            # 3. Dedicated Rationale column — fill ONLY when empty. Anything
            # already there may be human-written and must never be replaced.
            if ri is not None and ri != ni:
                cur_rat = str(row[ri] if ri < len(row) else "")
                if not cur_rat.strip():
                    parts = [summary]
                    if best:
                        parts.append(f"Src: {best}")
                    prog["rationale_filled"] += 1
                    if not dry_run:
                        updates.append(Cell(i + 1, ri + 1, " | ".join(parts)[:900]))

        if not dry_run and updates:
            for chunk_start in range(0, len(updates), 200):
                ws.update_cells(
                    updates[chunk_start:chunk_start + 200],
                    value_input_option="USER_ENTERED",
                )
                time.sleep(1.2)
    except Exception as e:  # noqa: BLE001
        prog["errors"].append(f"sheet pass: {e}")

    # ---- Airtable pass: summary-first justifications ----------------------
    pat_test = _test_row_pattern()
    for r in records:
        f = r.get("fields", {}) or {}
        if pat_test.search(str(f.get("Model Number", "")) + str(f.get("Product Name", ""))):
            continue  # probe rows get purged, not summarized
        justif = str(f.get("AI Pricing Justification") or "").strip()
        if not justif or justif.startswith("SUMMARY:"):
            continue
        summary, best = _summary_for(f)
        header_lines = [summary]
        if best:
            header_lines.append(f"Best source: {best}")
        new_justif = "\n".join(header_lines) + "\n\n" + justif
        prog["airtable_justif_summarized"] += 1
        if not dry_run:
            if not patch_record_by_id(r["id"], {"AI Pricing Justification": new_justif[:10000]}):
                prog["errors"].append(f"airtable patch failed: {r['id']}")
            time.sleep(0.25)

    return prog


@evaluator_router.post("/admin/sheet-repair")
def sheet_repair(dry_run: bool = True, _: bool = Depends(verify_admin_key)):
    """Repair tracker-sheet dates + write at-a-glance summaries (see _sheet_repair).

    dry_run=true -> counts + header diagnostics only. dry_run=false -> background job."""
    if dry_run:
        return _sheet_repair(dry_run=True)
    if _sheet_repair_state.get("running"):
        return {"started": False, "reason": "already running",
                "progress": _sheet_repair_state.get("progress", {})}
    import threading
    from datetime import datetime as _dt
    _sheet_repair_state["running"] = True
    _sheet_repair_state["started_at"] = _dt.utcnow().isoformat()

    def _job():
        try:
            _sheet_repair(dry_run=False)
        except Exception as e:  # noqa: BLE001
            _sheet_repair_state.setdefault("progress", {})["error"] = str(e)
            logger.error(f"sheet-repair job failed: {e}")
        finally:
            _sheet_repair_state["running"] = False

    threading.Thread(target=_job, daemon=True).start()
    return {"started": True, "note": "Background job launched. GET this path for progress."}


@evaluator_router.get("/admin/sheet-repair")
def sheet_repair_status(_: bool = Depends(verify_admin_key)):
    return {
        "running": _sheet_repair_state.get("running"),
        "started_at": _sheet_repair_state.get("started_at"),
        "progress": _sheet_repair_state.get("progress", {}),
    }


# ---------------------------------------------------------------------------
# Size resolution (v6.1) — drives accurate per-size pricing
# ---------------------------------------------------------------------------
import re as _re

_SIZE_UNIT_BY_CATEGORY: dict[str, str] = {
    "tv": "inch", "tv_monitor": "inch", "monitor": "inch",
    "washing_machine": "kg", "washer": "kg",
    "refrigerator": "litre", "fridge": "litre", "freezer": "litre", "chiller": "litre",
}


_COMMON_TV_INCHES = frozenset({
    19, 22, 24, 28, 32, 39, 40, 42, 43, 48, 49, 50, 55, 58, 60, 65, 70, 75, 77,
    80, 82, 83, 85, 86, 98, 100,
})


def identity_blank(value: Any) -> bool:
    """True when a brand or model value carries no information.

    The wizard sends the string "Unknown" when the label was not read, and
    "Unknown" is truthy: every `if not req.brand` check treated it as a real
    brand, so photo-read brands and models were never filled in.
    """
    return str(value or "").strip().lower() in (
        "", "unknown", "unkown", "n/a", "na", "none", "null", "not sure", "other", "-",
    )


def _infer_size_from_text(
    category: str, *texts: str, code_texts: tuple[str, ...] | None = None,
) -> tuple[float | None, str | None]:
    """Best-effort size inference from model number / vision text / titles.

    Returns (value, unit) or (None, None). Category-aware so we don't, e.g.,
    read a TV's '43' as litres.
    """
    cat = (category or "").lower().strip()
    unit = _SIZE_UNIT_BY_CATEGORY.get(cat)
    if not unit:
        return None, None

    blob = " ".join(t for t in texts if t).lower()
    if not blob:
        return None, None

    if unit == "inch":
        # explicit "55 inch" / '55"' first
        m = _re.search(r'(\d{2,3})\s*(?:inch|inches|"|”|in\b)', blob)
        if m:
            v = float(m.group(1))
            if 14 <= v <= 120:
                return v, "inch"
        # Then the diagonal inside a model code: UA55TU8000, 43A4K, HTC4388FS,
        # VP8843S, L3260KN. Only model codes are searched, and only for sizes
        # TVs are actually sold in: scanning every sentence for any two digits
        # read "60Hz" as a 60 inch TV and "100% functional" as 100 inches.
        codes = code_texts if code_texts is not None else texts
        for code in codes:
            token = _re.sub(r"[^a-z0-9]", "", str(code or "").lower())
            if identity_blank(code) or not _re.search(r"[a-z]", token):
                continue
            digits = _re.search(r"\d{2,}", token)
            if not digits:
                continue
            run = digits.group(0)
            for i in range(len(run) - 1):
                v = int(run[i:i + 2])
                if v in _COMMON_TV_INCHES:
                    return float(v), "inch"
    elif unit == "kg":
        m = _re.search(r'(\d{1,2}(?:\.\d)?)\s*kg', blob)
        if m:
            v = float(m.group(1))
            if 3 <= v <= 25:
                return v, "kg"
    elif unit == "litre":
        m = _re.search(r'(\d{2,4})\s*(?:litre|liter|litres|liters|ltr|l\b)', blob)
        if m:
            v = float(m.group(1))
            if 30 <= v <= 1000:
                return v, "litre"
    return None, None


# Rust, corrosion and dents are not grounds to reject any more (3 Dec 2026):
# dents, rust or stains go to a person (value_policy.reports_visible_wear).
_SERIOUS_DAMAGE = _re.compile(r"\b(major cracks?)\b")
_NEGATED = _re.compile(
    r"\b(no|not|none|without|free of|free from|zero|never|isn't|is not|aren't|doesn't|does not|n't)\b"
    r"[^.;,]{0,40}$"
)


def _reports_serious_damage(defect: dict) -> bool:
    """True when a defect entry reports a major crack.

    Low-severity entries and negated mentions ("no major cracks") do not count.
    """
    text = str(defect.get("description") or "").lower()
    severity = str(defect.get("severity") or "").lower()
    if severity == "low":
        return False
    for hit in _SERIOUS_DAMAGE.finditer(text):
        if not _NEGATED.search(text[:hit.start()]):
            return True
    return False


_SIZE_BOUNDS: dict[str, tuple[float, float]] = {
    "inch": (14, 120), "kg": (3, 25), "litre": (30, 1000),
}


def _vision_size(vision_result: dict | None, category: str) -> tuple[float, str] | None:
    """(value, unit) the vision model read for this category, if plausible."""
    if not vision_result:
        return None
    unit = _SIZE_UNIT_BY_CATEGORY.get((category or "").lower().strip())
    if not unit:
        return None
    try:
        value = float(vision_result.get("size_value") or 0)
    except (TypeError, ValueError):
        return None
    said = str(vision_result.get("size_unit") or "").lower().strip()
    said = {"inches": "inch", "in": "inch", "litres": "litre", "liters": "litre",
            "liter": "litre", "l": "litre", "kgs": "kg"}.get(said, said)
    low, high = _SIZE_BOUNDS[unit]
    if said != unit or not (low <= value <= high):
        return None
    return value, unit


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _load_policy(category: str, db: Session) -> PricingPolicy:
    """Load active pricing policy for *category* or raise 400."""
    policy = (
        db.query(PricingPolicy)
        .filter(
            PricingPolicy.category == category.lower().strip(),
            PricingPolicy.is_active.is_(True),
        )
        .first()
    )
    if not policy:
        raise HTTPException(
            status_code=400,
            detail=f"No active pricing policy found for category '{category}'.",
        )
    return policy


def _policy_to_data(policy: PricingPolicy) -> PricingPolicyData:
    return PricingPolicyData(
        category=policy.category,
        margin_pct=policy.margin_pct,
        max_offer_pct=policy.max_offer_pct,
        walkaway_pct=policy.walkaway_pct,
        depreciation_year1=policy.depreciation_year1 or 0.25,
        depreciation_year2_3=policy.depreciation_year2_3 or 0.15,
        depreciation_year4_5=policy.depreciation_year4_5 or 0.10,
        depreciation_year6_plus=policy.depreciation_year6_plus or 0.07,
        round_step_pct=policy.round_step_pct or 0.05,
        max_negotiation_rounds=policy.max_negotiation_rounds or 3,
        brand_premium_json=policy.brand_premium_json or {},
        condition_multiplier_json=policy.condition_multiplier_json or {},
    )


def _eval_image_data_url_to_jpeg_bytes(data_url: str) -> bytes:
    """Decode a data-URL or raw base64 appliance photo and normalize to JPEG bytes."""
    from PIL import Image

    payload = data_url.strip()
    if "," in payload:
        payload = payload.split(",", 1)[1]
    raw = base64.b64decode(payload)
    img = Image.open(io.BytesIO(raw))
    if img.mode in ("RGBA", "P", "LA"):
        img = img.convert("RGB")
    elif img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _upload_eval_image_data_to_s3(image_data: list[str], folder_id: str) -> list[str]:
    """Upload evaluation photos to S3 at uploads/{folder_id}/{index}.jpg. Best-effort."""
    import concurrent.futures

    from app.services.s3_service import upload_bytes_to_s3

    async def _run() -> list[str]:
        keys_out: list[str] = []
        for i, data_url in enumerate(image_data[:8]):
            if not (data_url or "").strip():
                continue
            try:
                jpeg_bytes = _eval_image_data_url_to_jpeg_bytes(data_url)
                key = f"uploads/{folder_id}/{i}.jpg"
                await upload_bytes_to_s3(jpeg_bytes, key, content_type="image/jpeg")
                keys_out.append(key)
            except Exception as e:
                logger.warning(f"Evaluate: S3 upload failed for image index {i}: {e}")
        return keys_out

    def _in_thread() -> list[str]:
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(_run())
        finally:
            loop.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_in_thread).result()


def _repressign_images_for_airtable(
    req_image_urls: list[str],
    trade_in_session_id: int | None,
    db: Session,
    expires_in_seconds: int = 7 * 24 * 3600,
    uploaded_s3_keys: list[str] | None = None,
) -> list[dict]:
    """Build a list of `{"url": "..."}` dicts for Airtable attachments.

    Priority:
      1. ``uploaded_s3_keys`` from this request (anonymous valuations / fresh keys).
      2. Keys on ``TradeInSession`` when ``trade_in_session_id`` is set.
      3. Raw ``req_image_urls`` (HTTP URLs).

    When S3 is configured, re-presign each key for *expires_in_seconds* (default 7 days)
    so Airtable can fetch the image after short-lived URLs expire.
    """
    raw_urls = [u for u in (req_image_urls or []) if u]
    raw_attachments = [{"url": u} for u in raw_urls]

    keys_to_sign: list[str] = []
    if uploaded_s3_keys:
        keys_to_sign = [k for k in uploaded_s3_keys if k][:8]
    elif trade_in_session_id:
        try:
            tis = (
                db.query(TradeInSession)
                .filter(TradeInSession.id == trade_in_session_id)
                .first()
            )
            if tis and tis.s3_keys:
                keys_to_sign = (
                    list(tis.s3_keys) if isinstance(tis.s3_keys, list) else []
                )[:8]
        except Exception as e:
            logger.warning(f"TradeInSession lookup for Airtable images failed: {e}")

    if not keys_to_sign:
        return raw_attachments

    try:
        from app.services.s3_service import _ensure_s3_client, settings as s3_settings
    except Exception:
        return raw_attachments

    client = _ensure_s3_client()
    if not client or not getattr(s3_settings, "aws_s3_bucket", None):
        return raw_attachments

    fresh: list[dict] = []
    for key in keys_to_sign[:8]:
        try:
            url = client.generate_presigned_url(
                "get_object",
                Params={"Bucket": s3_settings.aws_s3_bucket, "Key": key},
                ExpiresIn=expires_in_seconds,
            )
            if f".s3.{s3_settings.aws_region}.amazonaws.com" not in url:
                url = url.replace(
                    ".s3.amazonaws.com",
                    f".s3.{s3_settings.aws_region}.amazonaws.com",
                )
            fresh.append({"url": url})
        except Exception as e:
            logger.warning(f"Airtable: 7-day presign failed for {key}: {e}")

    return fresh or raw_attachments


# Airtable column names for the attribution fields, keyed by the
# ValuationSession / EvaluationAttribution attribute that feeds them.
_ATTRIBUTION_AIRTABLE_FIELDS = {
    "utm_source": "UTM Source",
    "utm_medium": "UTM Medium",
    "utm_campaign": "UTM Campaign",
    "utm_content": "UTM Content",
    "referrer": "Referrer",
    "landing_url": "Landing URL",
}


def _renormalise_unavailable_sources() -> bool:
    """Setting CONFIDENCE_RENORMALISE_UNAVAILABLE_SOURCES (default False, the
    safer behaviour: score exactly as before). Never raises."""
    try:
        from app.config import get_settings
        return bool(getattr(get_settings(), "confidence_renormalise_unavailable_sources", False))
    except Exception:  # noqa: BLE001
        return False


def _attribution_columns(req: EvaluateRequest) -> dict[str, Optional[str]]:
    """ValuationSession column values from the request's attribution block."""
    attr = getattr(req, "attribution", None)
    if attr is None:
        return {}
    return {name: getattr(attr, name, None) or None for name in _ATTRIBUTION_AIRTABLE_FIELDS}


def _channel_for(retail_price_source: str | None) -> str:
    """Which surface the evaluation came from, for the Airtable Channel column."""
    return "whatsapp" if (retail_price_source or "").strip().lower() == "whatsapp_category_estimate" else "web"


def _pulse_airtable_fields(vs: ValuationSession) -> dict[str, Any]:
    """Extra columns Pulse reads by name (EVALUATOR_CHANGES_REQUIRED.md E3).

    Session ID is the same 8-character Ref that Notes carries and the tracker
    sheet uses, so the three sources join on one token. Confidence and
    Decision are the engine values at write time. The attribution columns come
    from the stored session (one source for the live write and the backfill).
    Only the two Airtable write paths that tolerate unknown columns consume
    this dict (write_evaluation pre-filters by schema and _post_record
    self-heals on 422), so a column missing from the base drops that value
    and never the record.
    """
    out: dict[str, Any] = {
        "Session ID": str(vs.id)[:8],
        "Decision": vs.decision or "",
    }
    if vs.confidence_score is not None:
        try:
            out["Confidence"] = float(vs.confidence_score)
        except (TypeError, ValueError):
            pass
    for attr_name, column in _ATTRIBUTION_AIRTABLE_FIELDS.items():
        value = getattr(vs, attr_name, None)
        if value:
            out[column] = str(value)
    out.update(partner_service.airtable_fields(vs))
    out.update(outcome_service.airtable_fields(vs))  # OUTCOME LEDGER: Engine Version column
    return out


def _build_airtable_payload(
    vs: ValuationSession,
    req: EvaluateRequest,
    grade: str,
    images_for_airtable: list[dict],
    vertex_result: dict | None,
    *,
    had_image_inputs: bool = False,
    s3_configured: bool = False,
    pricing_justification: str = "",
) -> dict:
    """Assemble the Airtable 'Appliance Evaluations' record from the evaluation.

    Field names match the live Airtable base. Submission ID and Price Variance (%)
    are auto-generated by Airtable (autoNumber and formula respectively) and are
    therefore omitted from the payload.
    """
    product_name = " ".join(
        part for part in [
            (req.brand or "").strip(),
            (req.model or "").strip(),
            (req.category or "").strip(),
        ] if part
    ) or (req.category or "Unknown")

    vertex_price = 0.0
    vertex_observations = ""
    if isinstance(vertex_result, dict):
        try:
            vertex_price = float(vertex_result.get("estimated_price_kes") or 0) or 0.0
        except (TypeError, ValueError):
            vertex_price = 0.0
        vertex_observations = str(vertex_result.get("observations") or "")[:300]

    # Attachment summary: short one-line description of what's attached
    img_count = len(images_for_airtable or [])
    if img_count:
        attachment_summary = (
            f"{img_count} product image{'s' if img_count != 1 else ''} "
            f"(7-day presigned URL{'s' if img_count != 1 else ''})"
        )
    elif not had_image_inputs:
        attachment_summary = "No images submitted"
    elif not s3_configured:
        attachment_summary = "No images attached (S3 not configured)"
    else:
        attachment_summary = "Images not attached (upload or presign failed)"

    # Notes: combine the decision reason with any Vertex AI observations.
    # The 'Ref:' marker lets accept-offer / backfill patches find this row later.
    note_parts: list[str] = []
    if vs.decision_reason:
        note_parts.append(str(vs.decision_reason))
    if vertex_observations:
        note_parts.append(f"Vertex AI: {vertex_observations}")
    note_parts.append(f"Ref: {str(vs.id)[:8]}")
    notes = " | ".join(p for p in note_parts if p)[:2000]

    payload: dict[str, Any] = {
        "Date Submitted": datetime.now(timezone.utc).isoformat(),
        "Product Name": product_name,
        "Brand": req.brand or "",
        "Model Number": req.model or "",
        "Category": req.category or "",
        "Age (Years)": float(req.age_years or 0),
        "Condition": grade,
        "Product Images": images_for_airtable,
        "Customer Asking Price (KES)": float(req.seller_asking_price or 0),
        "AI Evaluated Price (KES)": float(vs.opening_offer or 0),
        "New Price (Estimate)": float(getattr(vs, "retail_price", 0) or 0),
        "Vertex AI Price (KES)": vertex_price,
        "Attachment Summary": attachment_summary,
        "Customer Name": req.seller_name or "",
        "Customer Phone": req.seller_phone or "",
        "Evaluation Status": vs.decision or "",
        "Notes": notes,
        "AI Pricing Justification": pricing_justification[:10000] if pricing_justification else "",
        "Country": getattr(vs, "country", "KE") or "KE",
        "Currency": getattr(vs, "currency_code", "KES") or "KES",
        # In-House Evaluator Price (KES) is intentionally omitted — filled by humans.
        # Submission ID and Price Variance (%) are auto-generated by Airtable.
    }
    # Size (only when known) — harmless if the column doesn't exist (writer drops it).
    _size_v = getattr(vs, "size_value", None)
    _size_u = getattr(vs, "size_unit", None)
    if _size_v and _size_u:
        payload["Size"] = f"{_size_v:g} {_size_u}"
    # Pulse fields (Session ID, Confidence, Decision, UTM/referrer/landing).
    # The stored session already carries the attribution columns, so read
    # them from vs rather than the request: one source for both writers.
    payload.update(_pulse_airtable_fields(vs))
    # Channel needs the request: flowcart.py sends whatsapp_category_estimate
    # for WhatsApp submissions, and that is the only signal distinguishing them
    # from the web wizard.
    payload["Channel"] = _channel_for(getattr(req, "retail_price_source", ""))
    return payload


def _build_airtable_payload_from_session(vs: ValuationSession) -> dict:
    """Reconstruct an Airtable record from a stored ValuationSession (for backfill).

    Uses only persisted columns — there is no live EvaluateRequest at backfill
    time. The session id is embedded in Notes so the backfill can be de-duped.
    """
    product_name = " ".join(
        part for part in [
            (vs.brand or "").strip(),
            (vs.model or "").strip(),
            (vs.category or "").strip(),
        ] if part
    ) or (vs.category or "Unknown")

    date_submitted = None
    if getattr(vs, "created_at", None):
        try:
            date_submitted = vs.created_at.isoformat()
        except Exception:
            date_submitted = None

    notes_parts: list[str] = []
    if vs.decision_reason:
        notes_parts.append(str(vs.decision_reason))
    notes_parts.append(f"Ref: {vs.id[:8]}")  # dedupe marker
    notes = " | ".join(notes_parts)[:2000]

    payload: dict[str, Any] = {
        "Date Submitted": date_submitted or datetime.now(timezone.utc).isoformat(),
        "Product Name": product_name,
        "Brand": vs.brand or "",
        "Model Number": vs.model or "",
        "Category": vs.category or "",
        "Age (Years)": float(vs.age_years or 0),
        "Condition": vs.condition_grade or "",
        "Customer Asking Price (KES)": float(vs.seller_asking_price or 0),
        "AI Evaluated Price (KES)": float(vs.opening_offer or 0),
        "New Price (Estimate)": float(getattr(vs, "retail_price", 0) or 0),
        "Customer Name": vs.seller_name or "",
        "Customer Phone": vs.seller_phone or "",
        "Evaluation Status": vs.decision or "",
        "Notes": notes,
        "Country": getattr(vs, "country", "KE") or "KE",
        "Currency": getattr(vs, "currency_code", "KES") or "KES",
    }
    sv = getattr(vs, "size_value", None)
    su = getattr(vs, "size_unit", None)
    if sv and su:
        payload["Size"] = f"{sv:g} {su}"
    payload.update(_pulse_airtable_fields(vs))
    return payload


_RETAIL_DOMAINS = (
    "jumia", "kilimall", "hotpoint", "jiji", "carrefour", "naivas",
    "electrohub", "avechi", "phoneplace", "samsung", "lg.com", "hisense",
    "ramtons", "vonhome", "mika", "roch",
)


def _best_source_url(urls: list[str]) -> str:
    """Pick the most credible retail link from grounded source URLs: prefer a
    known retailer domain, else the first URL."""
    for u in urls:
        if any(d in u.lower() for d in _RETAIL_DOMAINS):
            return u
    return urls[0] if urls else ""


def _extract_urls(text: str) -> list[str]:
    return _re.findall(r"https?://[^\s)\]>\"']+", text or "")


def _glance_summary(
    *,
    offer: float | None,
    new_price: float | None,
    new_verified: bool,
    confidence: float | None,
    decision: str,
    currency: str = "KES",
) -> str:
    """One-line, at-a-glance summary for the top of the justification cell."""
    parts = []
    if offer:
        parts.append(f"OFFER {currency} {float(offer):,.0f}")
    if new_price:
        tag = ""
        if new_verified is not None:
            tag = " (verified)" if new_verified else " (estimate)"
        parts.append(f"new ~{currency} {float(new_price):,.0f}{tag}")
    if confidence is not None:
        parts.append(f"confidence {float(confidence):.0f}%")
    if decision:
        parts.append(f"decision: {str(decision).upper()}")
    return "SUMMARY: " + " | ".join(parts)


def _enrich_justification(
    *,
    base_trace: str,
    price_verification: dict | None,
    internet_result,
    size_value: float | None,
    size_unit: str | None,
    size_source: str | None,
    reference_source: str,
    opening_offer: float | None = None,
    confidence: float | None = None,
    decision: str = "",
    currency: str = "KES",
    new_price_estimate: float | None = None,
) -> str:
    """Build the 'AI Pricing Justification' text (issue #8).

    Jul 2026: starts with a one-line SUMMARY + the most credible source link so
    the Airtable cell is readable at a glance; the full math trace and evidence
    follow below for anyone who wants the details.
    """
    pv0 = price_verification or {}
    _urls: list[str] = []
    if internet_result is not None:
        for s in (getattr(internet_result, "sources", None) or []):
            u = s.get("url") if isinstance(s, dict) else None
            if u:
                _urls.append(u)
    header = _glance_summary(
        offer=opening_offer,
        # Use the SAME figure that lands in the "New Price (Estimate)" column
        # (post matrix cross-check) — the summary must never contradict the
        # column sitting next to it.
        new_price=new_price_estimate or pv0.get("reconciled_price"),
        new_verified=bool(pv0.get("new_price_verified")),
        confidence=confidence,
        decision=decision,
        currency=currency,
    )
    best = _best_source_url(_urls)
    lines: list[str] = [header]
    if best:
        lines.append(f"Best source: {best}")
    lines.extend(["", "-" * 50, base_trace or "", "", "EVIDENCE & SOURCES", "-" * 50])

    # Size
    if size_value and size_unit:
        lines.append(f"Size used: {size_value:g} {size_unit} (source: {size_source or 'user'})")
    else:
        lines.append("Size: UNKNOWN — could not be provided or inferred (lowers confidence)")

    # Reference data. Since the Nov 2026 value policy none of it is the base of
    # the price: the value comes from the new price, and a matrix row for the
    # same model is weak evidence the trace above accounts for.
    if reference_source:
        lines.append(
            f"GreenBay reference data: {reference_source} (evidence only; the value comes from the new price)"
        )
    else:
        lines.append("GreenBay reference data: no row for this item; the value comes from the new price")

    # New-price verification + Gemini sources
    pv = price_verification or {}
    verified = pv.get("new_price_verified")
    reconciled = pv.get("reconciled_price")
    # Count only genuine NEW-price signals — trade-in intel (historical deals,
    # expert feedback, used listings) corroborates the item but does not verify
    # what a NEW unit costs, and must not be counted as doing so.
    num_new_signals = sum(
        1 for s in (pv.get("sources") or [])
        if s.get("tier") == "new_price_signal" and not s.get("is_estimate")
    )
    if verified:
        lines.append(
            f"New price: VERIFIED from {max(num_new_signals, 1)} live market source(s); "
            f"reconciled retail = KES {float(reconciled or 0):,.0f}"
        )
    else:
        # Do NOT claim review routing here — that decision belongs to the
        # engine and is stated in the trace; this line only reports sourcing.
        lines.append(
            "New price: NOT VERIFIED — no live market source returned a price; "
            "value is a category estimate."
        )

    # List the actual source URLs Gemini grounded on (real evidence)
    src_urls: list[str] = []
    if internet_result is not None:
        for s in (getattr(internet_result, "sources", None) or [])[:5]:
            url = s.get("url") if isinstance(s, dict) else None
            if url:
                src_urls.append(url)
    if src_urls:
        lines.append("Google/Gemini sources:")
        lines.extend(f"  - {u}" for u in src_urls)

    # Per-source price breakdown from reconciliation
    for s in (pv.get("sources") or []):
        tag = " (estimate)" if s.get("is_estimate") else ""
        lines.append(
            f"  · {s.get('source')}: KES {float(s.get('price') or 0):,.0f}{tag}"
        )

    return "\n".join(l for l in lines if l is not None)


def _policy_snapshot(policy: PricingPolicy) -> dict:
    return {
        "category": policy.category,
        "margin_pct": policy.margin_pct,
        "max_offer_pct": policy.max_offer_pct,
        "walkaway_pct": policy.walkaway_pct,
        "depreciation_year1": policy.depreciation_year1,
        "depreciation_year2_3": policy.depreciation_year2_3,
        "depreciation_year4_5": policy.depreciation_year4_5,
        "depreciation_year6_plus": policy.depreciation_year6_plus,
        "round_step_pct": policy.round_step_pct,
        "max_negotiation_rounds": policy.max_negotiation_rounds,
        "brand_premium_json": policy.brand_premium_json,
        "condition_multiplier_json": policy.condition_multiplier_json,
        "updated_at": str(policy.updated_at) if policy.updated_at else str(policy.created_at),
    }


# ---------------------------------------------------------------------------
# POST /evaluate
# ---------------------------------------------------------------------------
# What a customer is told when a person decides: no figure, no range, no
# confidence score and no reply time. The wizard has its own wording with the
# market's name and the customer's phone number; this is the API's.
REVIEW_CUSTOMER_MESSAGE = (
    "A specialist on our team will look at your item, confirm your offer and call you. "
    "You can also message us on WhatsApp."
)
NO_OFFER_TO_ACCEPT = (
    "Our team is confirming the offer for this item and will call you. "
    "There is no offer to accept yet."
)


# Decisions whose stored reason is written for the customer and names no figure.
_CUSTOMER_WORDED_DECISIONS = frozenset({"reject", "redirect_to_agents"})


def _customer_reason(decision: str | None, stored_reason: str | None, figure_shown: bool) -> str:
    """The reason text a browser may receive.

    When the customer was shown the offer, the engine's reason is theirs to
    read. When a person decides, the engine's reason names the indicative
    figure and the price sources, so the plain message goes out instead,
    whatever the stored decision has since become (talking to the team
    rewrites it). A turned-down item and a hand-over to our agents keep their
    text, which is written for the customer and carries no figure."""
    if figure_shown or (decision or "").strip().lower() in _CUSTOMER_WORDED_DECISIONS:
        return stored_reason or ""
    return REVIEW_CUSTOMER_MESSAGE


@evaluator_router.post("/evaluate", response_model=EvaluateResponse)
def evaluate_trade_in(req: EvaluateRequest, db: Session = Depends(get_db)):
    """Create a deterministic valuation for a trade-in submission."""
    eval_s3_keys: list[str] = []
    s3_configured_for_airtable = False
    timer = outcome_service.StageTimer()  # OUTCOME LEDGER: wall-clock time per stage
    try:
        # 0. Partner site (/mika, /vision-plus): is this item accepted there,
        # and where did the lead come from? Refuses with 422 before pricing.
        partner_ctx = partner_service.resolve(db, req)

        # 1. Load pricing policy
        policy = _load_policy(req.category, db)
        policy_data = _policy_to_data(policy)

        # 2. Normalize condition grade (N is new, never used)
        grade = CONDITION_GRADE_MAP.get(req.condition_grade.lower().strip(), "C")
        seller_grade = grade

        # 2b. Market. Every reference source below except the internet new-price
        # lookup holds Kenyan shilling figures, so a Uganda or Nigeria
        # evaluation skips them and prices from a local-currency lookup plus
        # the same value policy, its KES limits converted. The flow is the same
        # in every market: the engine's own conditions decide whether the
        # customer is shown an offer. See config.KES_REFERENCE_MARKETS.
        req_country = normalise_country(getattr(req, "country", "KE"))
        kes_reference = uses_kes_reference_data(req_country)
        local_per_kes = local_units_per_kes(req_country)
        _cc = get_currency_config(req_country)
        req_currency = str(_cc["code"])
        round_step = int(_cc["round_step"])
        if not kes_reference and _is_category_default_source(req.retail_price_source):
            # The wizard's per-category guess is a KES number; carry it into
            # the local currency so it is at least the right order of magnitude.
            req.retail_price = round(req.retail_price * local_per_kes)
        if not kes_reference:
            logger.info(
                f"Local pricing for {req_country}: KES reference data skipped, "
                f"prices in {req_currency}"
            )

        # 3. Gather comparables (Kenyan trade-in, Shopify and expert prices)
        if kes_reference:
            comp_result = get_comparables(
                category=req.category,
                brand=req.brand,
                model=req.model,
                db_session=db,
            )
        else:
            comp_result = ComparablesResult(
                comparables=[], count=0, weighted_average=0.0, confidence=0.0,
                sources_breakdown={"historical": 0, "shopify": 0, "expert": 0},
            )

        timer.lap("setup")  # OUTCOME LEDGER timing

        # 3b. Run vision analysis if photos were submitted
        vision_result = None
        vision_unavailable = False
        vision_unavailable_reason = ""
        if req.image_data:
            try:
                import asyncio
                import concurrent.futures
                from app.config import get_settings
                settings = get_settings()

                def _run_vision():
                    loop = asyncio.new_event_loop()
                    try:
                        return loop.run_until_complete(
                            analyze_images(
                                images_base64=req.image_data[:8],
                                category=req.category,
                                brand_hint=None if identity_blank(req.brand) else req.brand,
                                model_hint=None if identity_blank(req.model) else req.model,
                                age_years=req.age_years,
                                api_key=settings.anthropic_api_key,
                            )
                        )
                    finally:
                        loop.close()

                with concurrent.futures.ThreadPoolExecutor() as pool:
                    vision_result = pool.submit(_run_vision).result(timeout=120)
                logger.info(f"Vision analysis complete: grade={vision_result.get('condition_grade')}")
            except Exception as ve:
                # Photos were supplied but could not be analysed (third-party
                # outage, rate limit, bad response). Refusing outright stopped
                # the business every time Anthropic had an incident, so degrade
                # instead: price from the seller's own reported condition, cap
                # confidence, and force human review. This is NOT the stub that
                # was removed -- nothing is invented, the photos simply go
                # unread and the evaluation is labelled as such.
                logger.error(f"Vision analysis unavailable — degrading to seller-reported: {ve}")
                vision_result = None
                vision_unavailable = True
                vision_unavailable_reason = str(ve)[:200]

        timer.lap("vision")  # OUTCOME LEDGER timing

        # 3b-ii. Vertex AI (Gemini) secondary evaluation — advisory only.
        # Runs in a separate thread with its own event loop, matches the vision
        # analysis pattern above. Never blocks; any failure is logged and
        # `vertex_result` stays None.
        vertex_result = None
        # Its price is a KES estimate (Airtable "Vertex AI Price (KES)"), so it
        # is only asked for in a KES market.
        if req.image_data and kes_reference:
            try:
                import asyncio
                import concurrent.futures
                from greenbay_ai_evaluator.services.vertex_ai_service import vertex_evaluate

                def _run_vertex():
                    loop = asyncio.new_event_loop()
                    try:
                        return loop.run_until_complete(
                            vertex_evaluate(
                                images_base64=req.image_data[:3],
                                category=req.category,
                                brand=req.brand,
                                age=req.age_years,
                                working_status=req.condition_grade,
                            )
                        )
                    finally:
                        loop.close()

                with concurrent.futures.ThreadPoolExecutor() as pool:
                    vertex_result = pool.submit(_run_vertex).result(timeout=45)
                if vertex_result:
                    logger.info(
                        f"Vertex AI: grade={vertex_result.get('condition_grade')}, "
                        f"price={vertex_result.get('estimated_price_kes')}, "
                        f"observations={vertex_result.get('observations', '')[:100]}"
                    )
            except Exception as ve:
                logger.warning(f"Vertex AI skipped (timeout or error): {ve}")

        timer.lap("vertex_vision")  # OUTCOME LEDGER timing

        # 3c. Google Cloud Vision product identification (Google Lens equivalent)
        lens_result = None
        if req.image_data:
            try:
                from app.config import get_settings
                settings_for_lens = get_settings()
                lens_result = identify_product_multi(
                    images_b64=req.image_data[:3],  # Use first 3 images
                    category_hint=req.category,
                    brand_hint="" if identity_blank(req.brand) else req.brand,
                    model_hint="" if identity_blank(req.model) else req.model,
                    google_cloud_api_key=settings_for_lens.google_cloud_api_key,
                )
                if lens_result and lens_result.confidence > 20:
                    logger.info(
                        f"Google Lens identified: {lens_result.product_name}, "
                        f"brand={lens_result.brand}, model={lens_result.model}, "
                        f"price={lens_result.estimated_retail_price_kes}"
                    )
                    # Enrich request data with Google Lens findings
                    if lens_result.brand and identity_blank(req.brand):
                        req.brand = lens_result.brand
                    if lens_result.model and identity_blank(req.model):
                        req.model = lens_result.model
                    # Use Google Lens retail price as a reference if we don't have one
                    # (a KES figure, so never in a local-currency market)
                    if kes_reference and lens_result.estimated_retail_price_kes and (
                        not req.retail_price or req.retail_price <= 0
                    ):
                        req.retail_price = lens_result.estimated_retail_price_kes
                        req.retail_price_source = "google_lens"
                        logger.info(f"Using Google Lens retail price: {req.retail_price}")
            except Exception as le:
                logger.warning(f"Google Lens identification failed: {le}")

        timer.lap("lens")  # OUTCOME LEDGER timing

        # 3c-ii. Use the brand and model the photos actually show. The vision
        # model reads them off the label, but they were only ever logged: the
        # request kept "Unknown", the price lookup searched for an unknown
        # model, found nothing, and a category guess became the new price.
        if vision_result:
            _seen_brand = _label_text(vision_result.get("brand_detected"))
            _seen_model = _label_text(vision_result.get("model_detected"), 120)
            if _seen_brand and identity_blank(req.brand):
                req.brand = _seen_brand
                logger.info(f"Brand taken from the photos: {req.brand}")
            if _seen_model and identity_blank(req.model):
                req.model = _seen_model
                logger.info(f"Model taken from the photos: {req.model}")

        # 3d. Resolve appliance size (v6.1) — user value wins; else infer.
        size_value = req.size_value if (req.size_value and req.size_value > 0) else None
        size_unit = req.size_unit or _SIZE_UNIT_BY_CATEGORY.get((req.category or "").lower().strip())
        size_source = "user" if size_value else None
        if not size_value:
            _vision_obs = ""
            _vision_model = ""
            if vision_result:
                _vision_obs = " ".join(str(x) for x in (vision_result.get("key_observations") or []))
                _vision_model = str(vision_result.get("model_detected") or "")
            _lens_name = lens_result.product_name if lens_result else ""
            inferred_v, inferred_u = _infer_size_from_text(
                req.category, req.model, _vision_model, _vision_obs, _lens_name,
                code_texts=(req.model, _vision_model),
            )
            _seen_size = _vision_size(vision_result, req.category)
            if _seen_size:
                # A size the vision model read off a label or badge beats one
                # guessed from the digits of a model code.
                size_value, size_unit, size_source = _seen_size[0], _seen_size[1], "photo"
                logger.info(f"Size read from the photos: {size_value:g} {size_unit}")
            elif inferred_v:
                size_value, size_unit, size_source = inferred_v, inferred_u, "inferred"
                logger.info(f"Size inferred: {size_value} {size_unit} (from model/vision text)")
            else:
                logger.info("Size unknown: could not infer; pricing confidence will be lower")

        # 4. Score images (OpenCV if base64 data available)
        iq_result = score_images(
            image_urls=req.image_urls,
            image_data=req.image_data,
        )

        # 5. Assess risk (rule-based fraud detection)
        risk_result = assess_risk(
            category=req.category,
            image_urls=req.image_urls,
            image_data=req.image_data,
            seller_asking_price=req.seller_asking_price,
            retail_price=req.retail_price,
            condition_grade=req.condition_grade,
            age_years=req.age_years,
            db_session=db,
        )

        # 5b. Build defects list from request
        defects_dicts = [d.model_dump() for d in req.defects]

        # 5c. Merge vision results into scoring if available
        # Reasons found here for which a person must look at the evaluation;
        # the engine adds them to its own.
        person_reasons: list[str] = []
        if vision_result:
            # Use vision condition score if higher confidence
            vision_cond = vision_result.get("condition_score")
            if vision_cond is not None:
                # Blend: 60% vision, 40% seller-reported
                req.condition_score = vision_cond * 0.6 + req.condition_score * 0.4
            # Keep what the vision model saw with the evaluation, marked as its
            # own. These are free-text observations: the engine never turns one
            # into a deduction (97% of evaluations since 29 Sep carried one, a
            # counting artefact on top of the grade). One that describes a
            # functional fault sends the evaluation to a person.
            for defect in vision_result.get("defects", []):
                if isinstance(defect, dict):
                    defects_dicts.append({**defect, "source": "vision"})
            # Use vision photo quality if available
            viq = vision_result.get("photo_quality_score")
            if viq is not None:
                iq_result.score = viq

            # The seller's grade stands unless the photos are TWO grades worse.
            # "The worse of the seller and the photos" always lowered, and
            # "visible wear turns A into B" lowered again. Two grades apart is a
            # real disagreement: the photo grade prices the indication and a
            # person decides.
            # "New, never used" with photos that show use is priced as like new.
            vision_grade = str(vision_result.get("condition_grade") or "").upper().strip()
            _seller_grade = grade
            grade, _grade_needs_person, _grade_why = reconcile_grade(grade, vision_grade)
            if _grade_needs_person:
                person_reasons.append(_grade_why)
            if _grade_why:
                logger.info(f"Condition grade: seller={_seller_grade}, photos={vision_grade}: {_grade_why}")

        # 5d. The grade is condition only. There is no cap on the grade by age
        # any more: age is charged once, by the value policy's curve. (A clean
        # five-year-old fridge was paid as grade B and a ten-year-old as C on
        # top of the curve.)

        # 6a. Quality rejection pre-screening. Rust, corrosion and dents are
        # not on this list (3 Dec 2026): the team bought 3 of 26 items with
        # dents, rust or stains, so a person decides (the engine's
        # "visible_wear" rule), and the word "rust" never turns anyone away.
        HARD_REJECT_KEYWORDS = {
            "major_crack", "missing_part", "broken", "shattered", "severe_damage",
        }
        defect_types = {str(d.get("type") or "").lower() for d in defects_dicts}
        # "description" is optional: a defect sent without one was a 500 here.
        defect_descs = " ".join(str(d.get("description") or "").lower() for d in defects_dicts)

        # A description is only grounds to reject when it reports the damage.
        # Low-severity notes and negations are not a reason to turn a
        # customer away.
        is_hard_reject = bool(defect_types & HARD_REJECT_KEYWORDS) or any(
            _reports_serious_damage(d) for d in defects_dicts
        )
        grade_lower = req.condition_grade.lower().strip()
        if grade_lower in ("d", "poor", "not working"):
            is_hard_reject = True

        is_review_flag = req.age_years > 5 or grade_lower in ("partially working",)
        if grade_lower in ("partially working",):
            # A working fault: the engine prices nothing with a fault on its own.
            person_reasons.append("the seller says the item is only partially working")

        timer.lap("size_quality_risk")  # OUTCOME LEDGER timing

        # 6a. Multi-source price verification (5-point system)
        price_verification = None
        internet_price = None
        marketplace_avg = None
        shopify_avg = None
        expert_avg = None
        internet_result = None
        mkt_result = None
        # Price sources that were DOWN for this evaluation (infrastructure
        # failure, not "no data"). Named in the justification so an outage is
        # never silent; see compute_valuation(unavailable_sources=...).
        unavailable_sources: list[str] = []

        # --- Source A: Internet price lookup (v6: Gemini with Google Search grounding) ---
        try:
            internet_result = search_internet_price(
                brand=req.brand, model=req.model,
                category=req.category, condition=req.condition_grade,
                country=req_country,
                size_value=size_value, size_unit=size_unit,
            )
            internet_price = internet_result.launch_price
            logger.info(f"Internet price: {internet_price} (confidence: {internet_result.confidence})")
            _lookup_outage = internet_lookup_outage(internet_result)
            if _lookup_outage:
                unavailable_sources.append("internet_lookup")
                logger.warning(f"Internet price lookup DOWN: {_lookup_outage}")
        except Exception as e:
            logger.warning(f"Internet price lookup failed: {e}")
            unavailable_sources.append("internet_lookup")

        timer.lap("price_lookup")  # OUTCOME LEDGER timing

        # --- Source B: Live marketplace scraping (Jiji/Jumia Kenya) ---
        try:
            if not kes_reference:
                raise _KesOnlySource()
            import asyncio
            import concurrent.futures

            def _run_marketplace():
                loop = asyncio.new_event_loop()
                try:
                    return loop.run_until_complete(
                        get_marketplace_prices(
                            brand=req.brand, model=req.model,
                            category=req.category,
                        )
                    )
                finally:
                    loop.close()

            with concurrent.futures.ThreadPoolExecutor() as pool:
                mkt_result = pool.submit(_run_marketplace).result(timeout=15)
            marketplace_avg = mkt_result.avg_price if mkt_result.count > 0 else None
            logger.info(f"Marketplace: avg={marketplace_avg}, count={mkt_result.count}")
        except _KesOnlySource:
            pass
        except Exception as e:
            logger.warning(f"Marketplace scraping failed: {e}")
            unavailable_sources.append("marketplace_jiji_jumia")

        timer.lap("marketplace")  # OUTCOME LEDGER timing

        # --- Source C: Shopify inventory average ---
        try:
            if comp_result.sources_breakdown and comp_result.sources_breakdown.get("shopify", 0) > 0:
                shopify_avg = comp_result.weighted_average
            logger.info(f"Shopify inventory: avg={shopify_avg}")
        except Exception as e:
            logger.warning(f"Shopify lookup failed: {e}")

        # --- Source D: Expert feedback average (learning from past expert prices) ---
        try:
            if not kes_reference:
                raise _KesOnlySource()
            from sqlalchemy import func as sqla_func, desc as sqla_desc
            from greenbay_ai_evaluator.services.reference_data_service import (
                SHEET_INTERNAL_MARKER,
            )
            # Query expert feedback for similar products (same category + brand).
            # EXCLUDE sheet-synced internal prices: those are monitoring-only and
            # must NOT drive pricing (prices stay grounded in math + market data).
            expert_query = (
                db.query(ExpertPriceFeedback)
                .filter(
                    ExpertPriceFeedback.product_category == req.category,
                    ExpertPriceFeedback.brand == req.brand,
                    ExpertPriceFeedback.expert_price > 0,
                    ExpertPriceFeedback.expert_name != SHEET_INTERNAL_MARKER,
                )
            )
            # If we know the model, prefer exact model matches
            exact_model_prices = (
                expert_query
                .filter(ExpertPriceFeedback.model == req.model)
                .order_by(sqla_desc(ExpertPriceFeedback.created_at))
                .limit(10)
                .all()
            )
            if exact_model_prices:
                # Exact model match — highly relevant
                expert_avg = sum(f.expert_price for f in exact_model_prices) / len(exact_model_prices)
                logger.info(f"Expert feedback (exact model): avg={expert_avg}, count={len(exact_model_prices)}")
            else:
                # Fallback: same category + brand, weighted by recency
                brand_prices = (
                    expert_query
                    .order_by(sqla_desc(ExpertPriceFeedback.created_at))
                    .limit(20)
                    .all()
                )
                if brand_prices:
                    # Weight more recent feedback higher
                    total_weight = 0
                    weighted_sum = 0
                    for i, f in enumerate(brand_prices):
                        weight = 1.0 / (i + 1)  # Recency decay: 1, 0.5, 0.33, ...
                        weighted_sum += f.expert_price * weight
                        total_weight += weight
                    expert_avg = weighted_sum / total_weight if total_weight > 0 else None
                    logger.info(f"Expert feedback (brand-level): avg={expert_avg}, count={len(brand_prices)}")
                else:
                    logger.info("Expert feedback: no matching records found")
        except _KesOnlySource:
            pass
        except Exception as e:
            logger.warning(f"Expert feedback lookup failed: {e}")

        # --- Source E: Google Sheet historical prices (CR-2/CR-4) ---
        historical_avg = None
        try:
            if not kes_reference:
                raise _KesOnlySource()
            hist_data = get_historical_price(
                brand=req.brand,
                model=req.model,
                category=req.category,
                condition_grade=grade,
                age_years=req.age_years,
            )
            if hist_data:
                historical_avg = hist_data["price"]
                logger.info(
                    f"Historical price (Sheet): avg={historical_avg}, "
                    f"confidence={hist_data['confidence']}, "
                    f"points={hist_data['data_points']}"
                )
        except _KesOnlySource:
            pass
        except Exception as e:
            logger.warning(f"Historical price lookup failed: {e}")

        # --- Reconcile all sources (60% human intelligence / 40% AI market) ---
        db_comparables_avg = (
            comp_result.weighted_average if comp_result.count > 0 else None
        )
        try:
            price_verification = reconcile_retail_price(
                frontend_price=req.retail_price,
                internet_price=internet_price,
                marketplace_avg=marketplace_avg,
                shopify_avg=shopify_avg,
                expert_avg=expert_avg,
                historical_avg=historical_avg,
                comparables_avg=db_comparables_avg,
                frontend_source=req.retail_price_source,
            )

            # Add detailed breakdown if sources responded
            if internet_result:
                price_verification["internet_data"] = {
                    "launch_price": internet_result.launch_price,
                    "resale_range": [internet_result.current_resale_low, internet_result.current_resale_high],
                    "sources": internet_result.sources[:3],
                    "confidence": internet_result.confidence,
                    # Which provider answered: status tokens only ("ok",
                    # "http_error", ...). This dict is returned to the
                    # customer's browser, so the detail (HTTP status, provider
                    # error text) stays in the logs and the key-gated
                    # /tradein/health/services report.
                    "providers": {
                        name: (p or {}).get("status", "")
                        for name, p in (internet_result.providers or {}).items()
                    },
                }
            if unavailable_sources:
                price_verification["unavailable_sources"] = list(unavailable_sources)
            # How the new-price sources agreed (a token: agree, single_source,
            # uncertain, conflict ...). The engine sends a conflict to a person.
            _agreement = str(getattr(internet_result, "agreement", "") or "")
            if _agreement:
                price_verification["new_price_agreement"] = _agreement
            if mkt_result:
                price_verification["marketplace_data"] = {
                    "avg_price": mkt_result.avg_price,
                    "price_range": [mkt_result.min_price, mkt_result.max_price],
                    "listing_count": mkt_result.count,
                    "confidence": mkt_result.confidence,
                }
            if lens_result and lens_result.confidence > 0:
                price_verification["google_lens_data"] = {
                    "product_name": lens_result.product_name,
                    "brand": lens_result.brand,
                    "model": lens_result.model,
                    "category": lens_result.category,
                    "estimated_retail_price": lens_result.estimated_retail_price_kes,
                    "release_year": lens_result.release_year,
                    "labels": lens_result.labels[:5],
                    "web_entities": [
                        {"description": e["description"], "score": e.get("score", 0)}
                        for e in lens_result.web_entities[:5]
                    ],
                    "confidence": lens_result.confidence,
                }

            if expert_avg:
                price_verification["expert_data"] = {
                    "avg_price": expert_avg,
                    "confidence": 80.0,
                }

            # Airtable-derived human/AI ratio — DIAGNOSTIC ONLY (Jul 2026).
            # It used to multiply reconciled_price, which was defensible when
            # the blend sat near trade-in level, but reconciled is now a genuine
            # NEW-retail price: scaling it by an offer-level ratio distorts it,
            # and the calibrated acquisition ratios already learn the team
            # trend at the correct (offer) layer. Applying both would
            # double-correct. Recorded for observability, no longer applied.
            try:
                learn_ratio = get_historical_accuracy_ratio(req.brand, req.category)
                if learn_ratio is not None:
                    price_verification["airtable_accuracy_ratio_observed"] = learn_ratio
                    logger.info(
                        f"Airtable accuracy ratio (observed, not applied): {learn_ratio}"
                    )
            except Exception as ae:
                logger.warning(f"Airtable accuracy learning skipped: {ae}")

            logger.info(
                f"Price verification: {price_verification['num_sources']} sources, "
                f"reconciled={price_verification['reconciled_price']}, "
                f"frontend={req.retail_price}, expert_avg={expert_avg}"
            )
        except Exception as pve:
            logger.warning(f"Price reconciliation failed: {pve}")

        # Per-request diagnostic: prove multi-source pricing + learning-loop delta
        try:
            sb = comp_result.sources_breakdown or {}
            vpx = None
            if vertex_result and isinstance(vertex_result, dict):
                try:
                    _vp = float(vertex_result.get("estimated_price_kes") or 0)
                    vpx = _vp if _vp > 0 else None
                except (TypeError, ValueError):
                    vpx = None

            pv_without = None
            if price_verification:
                pv_without = reconcile_retail_price(
                    frontend_price=req.retail_price,
                    internet_price=internet_price,
                    marketplace_avg=marketplace_avg,
                    shopify_avg=shopify_avg,
                    expert_avg=expert_avg,
                    historical_avg=None,
                    comparables_avg=db_comparables_avg,
                    frontend_source=req.retail_price_source,
                )
            src_list = []
            if price_verification and price_verification.get("sources"):
                src_list = [x.get("source") for x in price_verification["sources"]]

            logger.info(
                "EVAL_PRICE_TRACE "
                f"brand={req.brand!r} category={req.category!r} "
                f"db_comparables_count={comp_result.count} db_sources={sb} "
                f"sheets_historical_kes={historical_avg} "
                "airtable_not_in_reconcile_blend=true "
                f"tavily_internet_kes={internet_price} marketplace_avg_kes={marketplace_avg} "
                f"shopify_inventory_kes={shopify_avg} expert_feedback_kes={expert_avg} "
                f"vertex_secondary_opinion_kes={vpx} "
                f"reconciled_retail_with_learner_kes={(price_verification or {}).get('reconciled_price')} "
                f"reconciled_retail_without_sheet_learner_kes={(pv_without or {}).get('reconciled_price')} "
                f"sources_used={src_list}"
            )
        except Exception as te:
            logger.warning(f"EVAL_PRICE_TRACE diagnostic failed: {te}")

        # 6b. Same-model closed deals. Evidence for staff only: the engine names
        # the figure in its trace and no longer floors or caps the offer with
        # it. The brand-level expert average is not passed: a brand is not an
        # item (one 208-litre fridge once capped every Samsung at 27,000).
        historical_team_avg_for_guardrails: float | None = None
        if historical_avg and historical_avg > 0:
            historical_team_avg_for_guardrails = historical_avg

        # 6b-v7. Reference data. None of it is a base value any more:
        #   pricing matrix, same model   a past BUY price: weak evidence, blended
        #                                at a quarter weight by the engine
        #   pricing matrix, brand + size confidence only
        #   stock sheet, same model      its list price, used for an alert only
        #                                (the sheet is a frozen copy of 23 May 2026)
        #   stock sheet, brand + size    confidence only
        reference_resale_value: float | None = None
        reference_source = ""
        reference_match_type = ""
        stock_list_price: float | None = None
        v6_has_matrix_match = False
        v6_has_sales_stock_match = False
        v6_matrix_new_price: float | None = None
        v6_matrix_age_years: float | None = None
        v6_matrix_grade: str | None = None

        try:
            # Sales stock and the pricing matrix are Kenyan shilling sheets.
            if not kes_reference:
                raise _KesOnlySource()
            # Priority 1: Exact model match in sales stock
            sales_result = lookup_sales_stock(
                brand=req.brand, model=req.model, category=req.category,
                size_value=size_value, size_unit=size_unit,
            )
            _exact_median = (sales_result or {}).get("median_selling_price")
            if (
                sales_result
                and sales_result.get("match_type") == "exact_model"
                and _exact_median
                and float(_exact_median) > 0
            ):
                stock_list_price = float(_exact_median)
                v6_has_sales_stock_match = True
                logger.info(
                    f"v7 ref: stock sheet has this model, list price KES "
                    f"{stock_list_price:,.0f} ({sales_result['count']} records): "
                    f"corroboration and list-price alert only"
                )

            # Pricing matrix match. A row is a past buy price for one model at
            # one age band and grade. It is passed to the engine with how it
            # matched; the engine decides what little weight it gets.
            matrix_result = lookup_matrix(
                brand=req.brand, model=req.model, category=req.category,
                size_value=size_value, size_unit=size_unit, age_years=req.age_years,
            )
            if matrix_result:
                v6_matrix_age_years = matrix_result.get("age_mid_years")
                v6_matrix_grade = matrix_result.get("grade_letter")
                # Capture the matrix NEW price separately — it is a genuine
                # new-retail signal, used as a fallback for New Price (Estimate).
                _mnp = matrix_result.get("new_price")
                try:
                    if _mnp and float(_mnp) > 0:
                        v6_matrix_new_price = float(_mnp)
                except (TypeError, ValueError):
                    pass
                rec_min = matrix_result.get("recommended_min") or 0
                rec_max = matrix_result.get("recommended_max") or 0
                if rec_min > 0 and rec_max > 0:
                    v6_has_matrix_match = True
                    reference_resale_value = (rec_min + rec_max) / 2
                    reference_source = "matrix"
                    reference_match_type = str(matrix_result.get("match_type") or "")
                elif matrix_result.get("new_price") and matrix_result["new_price"] > 0:
                    # A row with only a NEW price is not a buy price: it counts
                    # as a match for confidence and feeds New Price (Estimate).
                    v6_has_matrix_match = True
                if v6_has_matrix_match:
                    logger.info(
                        f"v7 ref: matrix match ({reference_match_type or 'new price only'}), "
                        f"buy price KES {reference_resale_value or 0:,.0f}"
                    )

            # The same brand, category AND size in the stock sheet supports the
            # identification and nothing else. Brand and category alone are not
            # even that: the Haier fridge median (14,000) produced a 7,000 offer
            # on a six-month-old fridge.
            if sales_result and sales_result.get("match_type") == "brand_category_size":
                v6_has_sales_stock_match = True
                logger.info(
                    f"v7 ref: stock sheet has this brand, category and size "
                    f"({sales_result['count']} records): confidence only"
                )

        except _KesOnlySource:
            pass
        except Exception as ref_err:
            logger.warning(f"v6 reference data lookup failed: {ref_err}")

        timer.lap("reference_lookups")  # OUTCOME LEDGER timing

        # 6c. Run deterministic offer engine with price verification
        result = compute_valuation(
            category=req.category,
            brand=req.brand,
            model=req.model,
            age_years=req.age_years,
            condition_grade=grade,
            condition_score=req.condition_score,
            defects=defects_dicts,
            seller_asking_price=req.seller_asking_price,
            image_quality_score=iq_result.score,
            risk_score=risk_result.score,
            comparables=comp_result.comparables,
            pricing_policy=policy_data,
            retail_price=req.retail_price,
            price_verification=price_verification,
            historical_team_avg=historical_team_avg_for_guardrails,
            reference_resale_value=reference_resale_value,
            reference_age_years=v6_matrix_age_years if reference_source == "matrix" else None,
            reference_grade=v6_matrix_grade if reference_source == "matrix" else None,
            retail_price_is_guess=_is_category_default_source(req.retail_price_source),
            reference_source=reference_source,
            reference_match_type=reference_match_type,
            stock_list_price=stock_list_price,
            person_reasons=person_reasons,
            has_matrix_match=v6_has_matrix_match,
            has_sales_stock_match=v6_has_sales_stock_match,
            unavailable_sources=unavailable_sources,
            renormalise_unavailable_sources=_renormalise_unavailable_sources(),
            round_step=round_step,
            defect_scale=local_per_kes,
            currency=req_currency,
            visible_wear=req.visible_wear,
            seller_grade=seller_grade,
        )
        # The grade the figure was priced at: C when dents, rust or stains were
        # reported. It is the grade stored, sent to Airtable and the tracker.
        grade = result.condition_grade

        timer.lap("engine")  # OUTCOME LEDGER timing

        # Uganda and Nigeria: the same flow as Kenya (owner's decision of 30 Nov
        # 2026). The engine's decision stands, in the local currency, and an
        # evaluation that meets its conditions for an instant offer is shown
        # one. Staff are told which sources the figure did not use, nothing more.
        if not kes_reference:
            result.pricing_justification = (
                f"LOCAL PRICING ({req_country}, {req_currency}). Priced from the "
                f"{req_country} new-price lookup and the same value policy as Kenya. "
                "The Kenyan sales stock, pricing matrix, tracker history, expert "
                "prices and Jiji/Jumia Kenya were not used.\n\n"
                + (result.pricing_justification or "")
            )

        # The customer sent photos and nobody could read them, so this price
        # rests entirely on what the seller told us. Never auto-accept it.
        if vision_unavailable:
            result.confidence_score = min(result.confidence_score, 60.0)
            result.decision = "review"
            result.decision_reason = (
                "AUTO-ROUTED TO HUMAN: photos were submitted but the vision "
                f"service was unavailable ({vision_unavailable_reason}), so the "
                "condition is the seller's own report and has not been verified "
                "against the images. " + (result.decision_reason or "")
            ).strip()
            result.pricing_justification = (
                "NOT PHOTO-VERIFIED — vision was unavailable for this evaluation; "
                "condition is seller-reported only.\n\n"
                + (result.pricing_justification or "")
            )

        # CR-7: Check per-image rejections
        rejected_images_data = None
        try:
            iq_with_rejections = score_images_with_rejections(
                image_urls=req.image_urls,
                image_data=req.image_data,
            )
            if iq_with_rejections.any_rejected:
                rejected_images_data = [
                    {
                        "index": r.index,
                        "reasons": r.reasons,
                        "width": r.width,
                        "height": r.height,
                    }
                    for r in iq_with_rejections.rejections
                    if r.rejected
                ]
                logger.info(f"CR-7: {iq_with_rejections.rejected_count} images rejected")
        except Exception as e:
            logger.warning(f"CR-7 image rejection check failed: {e}")

        # CR-3: Check for duplicate/resubmitted images
        redirect_info = None
        try:
            dup_check = check_duplicates(
                image_data_list=req.image_data,
                current_session_id="",
            )
            if dup_check.is_duplicate:
                result.decision = "redirect_to_agents"
                result.decision_reason = dup_check.message
                redirect_info = {
                    "whatsapp_number": "+254705919099",
                    "message": dup_check.message,
                }
                logger.info(f"CR-3: Duplicate detected, redirecting to agents")
        except Exception as e:
            logger.warning(f"CR-3 duplicate check failed: {e}")

        # Override decision based on rejection pre-screening
        if is_hard_reject:
            reject_reasons = []
            if defect_types & HARD_REJECT_KEYWORDS:
                reject_reasons.append(f"Detected issues: {', '.join(defect_types & HARD_REJECT_KEYWORDS)}")
            if grade_lower in ("d", "poor", "not working"):
                reject_reasons.append(f"Condition grade too low: {req.condition_grade}")
            result.decision = "reject"
            result.decision_reason = "Product does not meet minimum quality standards. " + "; ".join(reject_reasons)
            logger.info(f"Hard reject: {reject_reasons}")
        # CR-3: Smart rejection — age > 2 years + extensive wear = redirect
        elif req.age_years > 2 and grade_lower in ("d", "poor", "not working", "partially working", "working_issues"):
            result.decision = "redirect_to_agents"
            result.decision_reason = (
                f"Your {req.brand} {req.category} is {req.age_years:.0f} years old "
                f"with condition '{req.condition_grade}'. Our team can give you "
                f"a more accurate assessment. Please contact us directly."
            )
            redirect_info = {
                "whatsapp_number": "+254705919099",
                "message": result.decision_reason,
            }
            logger.info(f"CR-3 Smart redirect: age={req.age_years}, grade={grade_lower}")
        elif is_review_flag and result.decision not in ("reject", "redirect_to_agents", "review"):
            # Safety net only: the engine already sends items over 5 years old
            # and partially working ones to a person, with its reasons and the
            # indicative figure, and that text is kept.
            review_reasons = []
            if req.age_years > 5:
                review_reasons.append(f"Product age ({req.age_years:.0f} years) exceeds 5-year threshold")
            if grade_lower in ("partially working",):
                review_reasons.append("Product is only partially working")
            result.decision = "review"
            result.decision_reason = "Manual review required. " + "; ".join(review_reasons)
            logger.info(f"Flagged for review: {review_reasons}")

        timer.lap("checks")  # OUTCOME LEDGER timing

        # 7. Persist valuation session (country + currency resolved in step 2b)

        # New Price (Estimate): this column must reflect the genuine NEW-retail
        # price, NOT the blended reconciled figure (which mixes resale/acquisition
        # signals and reads low). Priority: Gemini -> matrix -> reconciled ->
        # frontend, with a matrix cross-check that rejects Gemini outliers
        # (wrong variant/bundle, e.g. 136,999 for an 8kg washer) when it
        # deviates >2x from the curated size/spec-specific matrix price.
        from greenbay_ai_evaluator.engine.offer_engine import select_new_price_estimate
        new_price_estimate, _np_source = select_new_price_estimate(
            gemini_new=internet_price or 0,
            matrix_new=v6_matrix_new_price or 0,
            reconciled=(price_verification or {}).get("reconciled_price") or 0,
            frontend_new=req.retail_price or 0,
            last_resort=req.retail_price or 0,
        )
        if "outlier" in _np_source:
            logger.warning(
                f"New-price cross-check: Gemini {internet_price} rejected as an "
                f"outlier vs matrix {v6_matrix_new_price} for {req.brand} "
                f"{req.model} ({req.category}) — using matrix price."
            )
        logger.info(
            f"New Price (Estimate) source [{_np_source}]: gemini={internet_price or '-'} "
            f"matrix={v6_matrix_new_price or '-'} -> {new_price_estimate}"
        )

        vs = ValuationSession(
            trade_in_session_id=req.trade_in_session_id,
            category=req.category,
            brand=req.brand,
            model=req.model,
            age_years=req.age_years,
            condition_grade=grade,
            condition_score=req.condition_score,
            defects=defects_dicts,
            seller_asking_price=req.seller_asking_price,
            seller_name=req.seller_name,
            seller_phone=req.seller_phone,
            image_quality_score=iq_result.score,
            risk_score=risk_result.score,
            retail_price=new_price_estimate,
            estimated_resale_value=result.estimated_resale_value,
            confidence_score=result.confidence_score,
            acquisition_ceiling=result.acquisition_ceiling,
            opening_offer=result.opening_offer,
            walkaway_limit=result.walkaway_limit,
            decision=result.decision,
            decision_reason=result.decision_reason,
            country=req_country,
            currency_code=req_currency,
            size_value=size_value,
            size_unit=size_unit,
            size_source=size_source,
            pricing_policy_snapshot=_policy_snapshot(policy),
            comparable_data={
                "count": comp_result.count,
                "weighted_average": comp_result.weighted_average,
                "confidence": comp_result.confidence,
            },
            **_attribution_columns(req),
            **partner_service.session_columns(partner_ctx),
        )
        db.add(vs)
        db.flush()  # Populate vs.id before creating ledger entries

        # 8. Decision ledger entry
        ledger = DecisionLedger(
            valuation_session_id=vs.id,
            event_type="evaluation_created",
            actor="system",
            data={
                "decision": result.decision,
                "opening_offer": result.opening_offer,
                "ceiling": result.acquisition_ceiling,
                "resale_value": result.estimated_resale_value,
            },
        )
        db.add(ledger)

        # 9. If decision is negotiate or accept, also log offer_made
        if result.decision in ("negotiate", "accept"):
            offer_ledger = DecisionLedger(
                valuation_session_id=vs.id,
                event_type="offer_made",
                actor="system",
                data={
                    "offer_amount": result.opening_offer,
                    "ceiling": result.acquisition_ceiling,
                },
            )
            db.add(offer_ledger)

            # Also persist round 1 (system opening offer)
            round1 = NegotiationRound(
                valuation_session_id=vs.id,
                round_number=1,
                actor="system",
                offer_amount=result.opening_offer,
                ceiling_at_time=result.acquisition_ceiling,
                decision=result.decision,
                reason=result.decision_reason,
            )
            db.add(round1)

        try:
            from app.config import get_settings as _get_s3_settings

            _st = _get_s3_settings()
            s3_configured_for_airtable = bool(
                (_st.aws_s3_bucket or "").strip()
                and (_st.aws_access_key_id or "").strip()
                and (_st.aws_secret_access_key or "").strip()
            )
        except Exception:
            s3_configured_for_airtable = False

        if req.image_data and s3_configured_for_airtable:
            try:
                folder_id = (
                    str(req.trade_in_session_id)
                    if req.trade_in_session_id is not None
                    else str(vs.id)
                )
                eval_s3_keys = _upload_eval_image_data_to_s3(req.image_data, folder_id)
                if eval_s3_keys:
                    vs.image_s3_keys = eval_s3_keys
                if req.trade_in_session_id is not None and eval_s3_keys:
                    tis_row = (
                        db.query(TradeInSession)
                        .filter(TradeInSession.id == req.trade_in_session_id)
                        .first()
                    )
                    if tis_row:
                        tis_row.s3_keys = eval_s3_keys
            except Exception as e:
                logger.warning(f"Evaluate: S3 persist for evaluation images failed: {e}")

        timer.lap("persistence")  # OUTCOME LEDGER timing

        # Partner site: the credit offer, its ledger row and funnel events.
        partner_block = partner_service.after_evaluation(db, partner_ctx, vs)

        # OUTCOME LEDGER: freeze what the engine knew, compute the shadow offer,
        # open the outcome row. Never raises and never changes the result.
        outcome_service.open_outcome(db, vs, result, evidence=locals())

        db.commit()
        db.refresh(vs)

        logger.info(
            f"Valuation created: session={vs.id}, decision={result.decision}, "
            f"offer={result.opening_offer}"
        )

        # CR-3: Store image hashes for rejected sessions
        try:
            store_session_hashes(
                image_data_list=req.image_data,
                session_id=str(vs.id),
                decision=result.decision,
            )
        except Exception as e:
            logger.warning(f"CR-3 hash storage failed: {e}")

        # Issue #8: enrich the justification with real evidence — Gemini source
        # links, new-price verification status, size used, and the formula.
        enriched_justification = _enrich_justification(
            base_trace=result.pricing_justification,
            price_verification=price_verification,
            internet_result=internet_result,
            size_value=size_value,
            size_unit=size_unit,
            size_source=size_source,
            reference_source=reference_source,
            opening_offer=result.opening_offer,
            confidence=result.confidence_score,
            decision=result.decision,
            currency=req_currency,
            new_price_estimate=new_price_estimate,
        )

        # Airtable: backup data repository (async, non-blocking, write-only)
        try:
            if not enriched_justification:
                logger.warning("Pricing justification is empty — this should not happen")

            images_for_airtable = _repressign_images_for_airtable(
                req_image_urls=req.image_urls,
                trade_in_session_id=req.trade_in_session_id,
                db=db,
                uploaded_s3_keys=eval_s3_keys if eval_s3_keys else None,
            )
            airtable_payload = _build_airtable_payload(
                vs=vs,
                req=req,
                grade=grade,
                images_for_airtable=images_for_airtable,
                vertex_result=vertex_result,
                had_image_inputs=bool(req.image_data or req.image_urls),
                s3_configured=s3_configured_for_airtable,
                pricing_justification=enriched_justification,
            )
            logger.info(
                f"Airtable payload: justification_len={len(result.pricing_justification)}, "
                f"vertex_price={airtable_payload.get('Vertex AI Price (KES)')}, "
                f"customer_name={airtable_payload.get('Customer Name')!r}"
            )
            airtable_write_async(airtable_payload)
            logger.info("Airtable: write dispatched (fire-and-forget)")
        except Exception as e:
            logger.warning(f"Airtable dispatch failed: {e}")

        # CR-4: mirror the evaluation into the tracker Google Sheet (async,
        # non-blocking). Header-aware writer so columns align with the real sheet,
        # and the SAME reconciled new price we send to Airtable (1:1 match).
        # Kenya rows go to the KES tab the acquisition ratios and pricing
        # learner train on; Uganda/Nigeria rows go to their own market tab in
        # the same spreadsheet so a UGX/NGN row can never corrupt either.
        try:
            import threading

            _sheet_item = " ".join(
                p for p in [(req.brand or "").strip(), (req.model or "").strip()] if p
            ) or (req.category or "Item")
            _status_map = {
                "accept": "Accepted", "reject": "Rejected",
                "redirect_to_agents": "Rejected", "negotiate": "Pending",
                "review": "Under Review",
            }

            # Sheet rationale: the same at-a-glance summary + best link that
            # tops the Airtable justification, then the Ref marker (used by
            # dedupe/cleanup — must stay present).
            # Ref precedes the (potentially very long) source URL so the [:900]
            # truncation can never cut off the dedupe/cleanup marker.
            _sheet_note_parts = [
                _glance_summary(
                    offer=result.opening_offer,
                    # Same figure as the sheet's own new_price column.
                    new_price=new_price_estimate,
                    new_verified=bool((price_verification or {}).get("new_price_verified")),
                    confidence=result.confidence_score,
                    decision=result.decision,
                    currency=req_currency,
                ),
                f"Ref: {str(vs.id)[:8]}",
            ]
            _best_link = _best_source_url(
                [s.get("url") for s in (getattr(internet_result, "sources", None) or [])
                 if isinstance(s, dict) and s.get("url")]
            )
            if _best_link:
                _sheet_note_parts.append(f"Src: {_best_link}")
            _sheet_notes = " | ".join(_sheet_note_parts)[:900]

            def _append_sheet():
                from greenbay_ai_evaluator.services.reference_data_service import (
                    append_market_tracker_row,
                    append_tracker_row,
                )
                if not kes_reference:
                    append_market_tracker_row(
                        req_country,
                        currency=req_currency,
                        item=_sheet_item,
                        model=req.model or "",
                        new_price=new_price_estimate,
                        ai_price=result.opening_offer,
                        ai_confidence=result.confidence_score,
                        customer_price=req.seller_asking_price,
                        condition=grade,
                        age=str(req.age_years) if req.age_years is not None else "",
                        status=_status_map.get(result.decision, "Pending"),
                        notes=_sheet_notes,
                    )
                    return
                append_tracker_row(
                    item=_sheet_item,
                    model=req.model or "",
                    new_price=new_price_estimate,
                    ai_price=result.opening_offer,
                    ai_confidence=result.confidence_score,
                    customer_price=req.seller_asking_price,
                    condition=grade,
                    # Age is TRAINING DATA for the ratio calibration — omitting
                    # it made every live row train as the 2.0y default.
                    age=str(req.age_years) if req.age_years is not None else "",
                    status=_status_map.get(result.decision, "Pending"),
                    notes=_sheet_notes,
                )

            threading.Thread(target=_append_sheet, daemon=True).start()
            logger.info(
                "CR-4: tracker sheet append queued "
                + ("(header-aware)" if kes_reference else f"({req_country} market tab)")
            )
        except Exception as e:
            logger.warning(f"CR-4 Google Sheet append failed: {e}")

        # A person decides: the customer is told so, with no figure.
        customer_message: str | None = None
        if result.decision == "review":
            customer_message = REVIEW_CUSTOMER_MESSAGE

        # v6 WS7: Internal WhatsApp notification (every outcome)
        try:
            from greenbay_ai_evaluator.services.internal_notification_service import (
                notify_internal_team,
            )
            _outcome = "NEEDS REVIEW" if result.decision == "review" else result.decision.upper()
            notify_internal_team({
                "outcome": _outcome,
                "product": f"{req.brand} {req.model} {req.category}".strip(),
                "ai_price": result.opening_offer,
                "currency": req_currency,
                "confidence": result.confidence_score,
                "customer_name": req.seller_name or "",
                "customer_phone": req.seller_phone or "",
                "session_id": vs.id,
            })
        except Exception as _notify_err:
            logger.warning(f"v6 internal notification failed: {_notify_err}")

        # Email CX the leads worth phoning back. Most evaluations route to
        # human review, so this is where the callable ones surface.
        try:
            from greenbay_ai_evaluator.services.email_service import (
                snapshot_session, send_qualified_lead_email,
            )
            send_qualified_lead_email(snapshot_session(vs), _outcome)
        except Exception as _lead_err:
            logger.warning(f"Qualified-lead email failed: {_lead_err}")

        outcome_service.close_timings(db, vs, timer)  # OUTCOME LEDGER: after-commit time and total

        # NO FIGURE FOR A CUSTOMER WHOSE ITEM GOES TO A PERSON (30 Nov 2026).
        # The engine's guide figure is stored (the session row, the outcome
        # ledger, Airtable, the tracker, the lead email, the staff page) and is
        # left out of everything the browser receives: the four money fields,
        # the reason text (it names the figure) and the price sources. On a
        # partner page the credit, when there is one, travels in ``partner``.
        figure_shown = outcome_service.engine_figure_is_shown(result.decision, result.confidence_score)
        return EvaluateResponse(
            session_id=vs.id,
            estimated_resale_value=result.estimated_resale_value if figure_shown else None,
            confidence_score=result.confidence_score,
            acquisition_ceiling=result.acquisition_ceiling if figure_shown else None,
            opening_offer=result.opening_offer if figure_shown else None,
            walkaway_limit=result.walkaway_limit if figure_shown else None,
            decision=result.decision,
            decision_reason=_customer_reason(result.decision, result.decision_reason, figure_shown),
            condition_grade=grade,
            risk_score=risk_result.score,
            comparable_count=comp_result.count,
            pricing_policy_version=(
                str(policy.updated_at) if policy.updated_at else str(policy.created_at)
            ),
            price_verification=price_verification if figure_shown else None,
            currency_code=req_currency,
            country=req_country,
            customer_message=customer_message,
            rejected_images=rejected_images_data,
            redirect_info=redirect_info,
            partner=partner_block,
        )

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        import traceback
        tb = traceback.format_exc()
        logger.opt(raw=True).error(f"Evaluation failed: {tb}\n")
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# v6 WS6: POST /{session_id}/accept-offer
# ---------------------------------------------------------------------------
@evaluator_router.post("/{session_id}/accept-offer")
def accept_offer(
    session_id: str,
    body: dict | None = Body(default=None),
    db: Session = Depends(get_db),
):
    """Customer accepts the AI offer. Updates DB + Airtable + sends notification."""
    vs = db.query(ValuationSession).filter(ValuationSession.id == session_id).first()
    if not vs:
        raise HTTPException(404, "Valuation session not found")

    # Accepting twice, or flipping a decision after the fact, must not silently
    # overwrite what the team has already been told. These routes carry no auth,
    # so anyone holding a session id could otherwise rewrite its outcome.
    if vs.final_decision and vs.final_decision != "accepted":
        raise HTTPException(409, f"This evaluation is already {vs.final_decision}.")

    # An evaluation that went to a person has no offer to accept: the customer
    # was shown no figure, and this route carries no auth, so without this check
    # anyone holding the session id could "accept" the engine's guide figure.
    # A partner swap has its own rule (the credit; partner_service.on_accept
    # refuses when there is none). Accepting twice stays harmless.
    if (
        vs.final_decision != "accepted"
        and not getattr(vs, "partner_id", None)
        and not outcome_service.engine_figure_was_shown(db, vs)
    ):
        raise HTTPException(409, NO_OFFER_TO_ACCEPT)

    # The customer accepts the figure they were shown, which after the one
    # improved offer is not opening_offer. The browser is never trusted with
    # that figure: it is clamped to what the app may pay (at most 10% above
    # the opening offer, rounded down to the market's step, never above the
    # acquisition ceiling and never above what the customer asked for), so an
    # unauthenticated caller cannot name their own price.
    accepted_amount = None
    if isinstance(body, dict):
        try:
            raw = float(body.get("accepted_amount") or 0)
            if raw > 0:
                from greenbay_ai_evaluator.services.improved_offer import (
                    clamp_accepted_amount, round_step_for,
                )
                accepted_amount = clamp_accepted_amount(
                    raw,
                    opening_offer=vs.opening_offer,
                    acquisition_ceiling=vs.acquisition_ceiling,
                    round_step=round_step_for(vs.country),
                    # The figure they named when asked, else the asking price
                    # stored at evaluation.
                    customer_price=body.get("customer_price") or vs.seller_asking_price,
                    # On a partner site the credit floor can sit above the
                    # engine's figures (an item worth KES 300 still gets 500).
                    floor_amount=vs.partner_offer if getattr(vs, "partner_id", None) else None,
                )
                if accepted_amount != raw:
                    logger.warning(
                        f"accept-offer: clamped {raw:,.0f} to the improved-offer cap "
                        f"{accepted_amount:,.0f} for session {session_id[:8]}"
                    )
        except (TypeError, ValueError):
            accepted_amount = None

    # Partner site: the credit (floor and nominal rules applied) is what the
    # customer gets, and their reference is created with it.
    partner_reference = None
    partner_credit = None
    partner_newly = False
    partner_result = partner_service.on_accept(db, vs, accepted_amount)
    if partner_result is not None:
        accepted_amount, partner_reference, partner_credit, partner_newly = partner_result

    vs.decision = "accepted"
    vs.final_decision = "accepted"
    vs.final_offer = accepted_amount if accepted_amount else vs.opening_offer
    db.commit()
    # OUTCOME LEDGER: the customer accepted, and at what amount. Never raises.
    outcome_service.record_customer_decision(db, session_id, decision="accepted", amount=vs.final_offer)

    # Update Airtable record
    try:
        from greenbay_ai_evaluator.services.airtable_service import patch_record_fields
        patch_record_fields(session_id, {
            "Evaluation Status": "accepted",
            "Customer Decision": "accepted",
            # OUTCOME LEDGER: was "AI Evaluated Price (KES)". The AI price is never
            # patched after creation; a base without this column drops the value.
            "Accepted Amount": float(vs.final_offer or 0),
        })
    except Exception as e:
        logger.warning(f"Airtable accept-offer patch failed: {e}")

    # Send internal notification
    try:
        from greenbay_ai_evaluator.services.internal_notification_service import notify_internal_team
        currency = vs.currency_code or "KES"
        alert = {
            "outcome": "ACCEPTED",
            "product": f"{vs.brand} {vs.model} {vs.category}".strip(),
            "ai_price": vs.opening_offer or 0,
            "currency": currency,
            "confidence": vs.confidence_score or 0,
            "customer_name": vs.seller_name or "",
            "customer_phone": vs.seller_phone or "",
            "session_id": session_id,
        }
        if partner_credit is not None:
            # Partner swap: one alert, labelled with the partner and reference.
            from greenbay_ai_evaluator.partners.notify import whatsapp_payload
            from greenbay_ai_evaluator.partners.reports import is_test_row
            alert = (whatsapp_payload(partner_credit, alert)
                     if partner_newly and not is_test_row(vs.model, vs.seller_name) else None)
        if alert:
            notify_internal_team(alert)
    except Exception as e:
        logger.warning(f"Accept notification failed: {e}")

    # Partner swap: email the people named for "accepted" in its config.
    if partner_credit is not None and partner_newly:
        try:
            from greenbay_ai_evaluator.partners.notify import notify as partner_notify
            from greenbay_ai_evaluator.partners.config import get_partner as _gp
            if (_gp(partner_credit.partner_id) and (_gp(partner_credit.partner_id).flow or {}).get("cx_alerts")):
                from greenbay_ai_evaluator.partners import swap as partner_swap
                partner_swap.send("accepted", partner_credit, vs, decision="accepted")
            else:
                partner_notify("accepted", partner_credit)
        except Exception as e:
            logger.warning(f"Partner accept email failed: {e}")

    # Issue #13: email the GreenBay team that the price was accepted.
    # Fail-safe by design: prefers SMTP when SMTP_HOST is configured, falls back
    # to SES; if neither is usable it logs one warning and returns without
    # raising — it can never break the accept flow.
    try:
        from greenbay_ai_evaluator.services.email_service import (
            snapshot_session, send_evaluation_outcome_email,
        )
        send_evaluation_outcome_email(snapshot_session(vs), "ACCEPTED")
    except Exception as e:
        logger.warning(f"Accept email failed: {e}")

    if partner_reference:
        return AcceptOfferResponse(
            session_id=session_id,
            decision="accepted",
            final_offer=float(vs.final_offer or 0),
            reference=partner_reference,
            message=(
                f"Your offer is accepted. Your reference is {partner_reference}. "
                "Our team will call you to arrange the inspection. Your credit is "
                "issued once the item has been checked."
            ),
        )

    return AcceptOfferResponse(
        session_id=session_id,
        decision="accepted",
        final_offer=float(vs.final_offer or 0),
        message=(
            "Your offer is accepted. Our sourcing team has been notified and "
            "will contact you to arrange collection and confirm the final "
            "amount after inspecting the item."
        ),
    )


# ---------------------------------------------------------------------------
# v6 WS8: POST /{session_id}/rejection-choice
# ---------------------------------------------------------------------------
@evaluator_router.post("/{session_id}/rejection-choice")
def rejection_choice(
    session_id: str,
    body: RejectionChoiceRequest,
    db: Session = Depends(get_db),
):
    """Customer turns the offer down and picks an alternative (A/B/C).

    A  list it on GreenBay at their price. The wizard sends the full form to
       POST /{session_id}/listing-request (api/listing_router.py); a bare "A"
       here records the choice and asks the vendor managers to follow up.
    B  10/90 split.
    C  talk to our team: that market's CX list is emailed what it needs to
       call the customer back.
    """
    vs = db.query(ValuationSession).filter(ValuationSession.id == session_id).first()
    if not vs:
        raise HTTPException(404, "Valuation session not found")

    # An accepted offer is a deal the team has already been told about. This
    # route carries no auth, so it must not be able to turn one into a
    # rejection.
    if vs.final_decision == "accepted":
        raise HTTPException(409, "This evaluation is already accepted.")

    option = body.option.upper()
    # The 10/90 split answers with 10% and 90% of our offer. An evaluation that
    # went to a person has no offer, and those two amounts would give away the
    # guide figure the customer was never shown.
    if option == "B" and not outcome_service.engine_figure_was_shown(db, vs):
        raise HTTPException(409, NO_OFFER_TO_ACCEPT)
    vs.decision = f"rejected_option_{option}"
    vs.final_decision = f"rejected_option_{option}"

    upfront: float | None = None
    balance: float | None = None
    currency = vs.currency_code or "KES"

    if option == "A":
        message = (
            "Our team has your request to list this item at your price. "
            "They will contact you for the details needed to complete the listing."
        )
    elif option == "B":
        offer = vs.opening_offer or 0
        # 10% to the nearest 100, halves up, and the rest of the offer as the
        # balance, so the two always add up to the offer. round(x, -2) is
        # banker's rounding: KES 24,500 gave 2,400 + 22,000 = 24,400, while the
        # wizard (frontend/app.js, showOtherOptions: CHANGE BOTH TOGETHER) had
        # shown 2,500 + 22,100.
        upfront = float(int(offer / 1000 + 0.5 + 1e-9) * 100)
        balance = float(offer - upfront)
        vs.final_offer = upfront
        message = (
            f"Great choice! You'll receive {currency} {upfront:,.0f} upfront, "
            f"and {currency} {balance:,.0f} when the item sells (within 90 days). "
            f"Our sourcing team will contact you to arrange collection and settle "
            f"the amounts directly with you."
        )
    else:  # C
        message = (
            "Our team has your details and will contact you to talk through "
            "your options. You can also message us on WhatsApp."
        )

    db.commit()
    # OUTCOME LEDGER: which option was chosen (C is "talk to our team"). Never raises.
    outcome_service.record_rejection_choice(db, session_id, option=option, desired_price=body.customer_asking_price)

    # Update Airtable
    try:
        from greenbay_ai_evaluator.services.airtable_service import patch_record_fields
        patch_record_fields(session_id, {
            "Evaluation Status": f"rejected_option_{option}",
            "Customer Decision": f"rejected_option_{option}",
        })
    except Exception as e:
        logger.warning(f"Airtable rejection-choice patch failed: {e}")

    # Internal notification (never for a ZZTEST / ZZSMOKE probe row)
    option_labels = {"A": "List on GreenBay at my price", "B": "10/90 Split", "C": "Talk to Team"}
    option_label = f"Option {option}: {option_labels.get(option, option)}"
    try:
        from greenbay_ai_evaluator.partners.reports import is_test_row
        from greenbay_ai_evaluator.services.internal_notification_service import notify_internal_team
        if not is_test_row(vs.model, vs.seller_name):
            notify_internal_team({
                "outcome": "REJECTED",
                "product": f"{vs.brand} {vs.model} {vs.category}".strip(),
                "ai_price": vs.opening_offer or 0,
                "currency": currency,
                "confidence": vs.confidence_score or 0,
                "customer_name": vs.seller_name or "",
                "customer_phone": vs.seller_phone or "",
                "session_id": session_id,
                "extra": option_label,
            })
    except Exception as e:
        logger.warning(f"Rejection notification failed: {e}")

    # Email the people who act on this choice, in the customer's market, with
    # the photos: CX for "talk to our team", the vendor managers for a
    # listing, the market team for the 10/90 split (as before).
    try:
        from greenbay_ai_evaluator.services.email_service import (
            snapshot_session, send_evaluation_outcome_email,
        )
        from greenbay_ai_evaluator.services import rejection_email_service as rejection_emails
        snap = snapshot_session(vs)
        if option == "C":
            from greenbay_ai_evaluator.services.improved_offer import (
                improved_offer_cap, round_step_for,
            )
            # The improved offer is the browser's word; never report more
            # than the app could have offered.
            shown = None
            if body.improved_offer and vs.opening_offer and body.improved_offer > vs.opening_offer:
                shown = min(body.improved_offer, improved_offer_cap(
                    vs.opening_offer, vs.acquisition_ceiling, round_step_for(vs.country)))
                if shown <= vs.opening_offer:
                    shown = None  # the cap left no room: there was no improvement
            rejection_emails.send_cx_callback_email({
                **snap,
                "image_s3_keys": getattr(vs, "image_s3_keys", None),
                "customer_price": body.customer_asking_price or None,
                "improved_offer": shown,
            })
        elif option == "A":
            rejection_emails.send_outcome_email_to(
                rejection_emails.VENDOR_MANAGERS, snap, "REJECTED", option_label)
        else:
            send_evaluation_outcome_email(snap, "REJECTED", option_label)
    except Exception as e:
        logger.warning(f"Rejection email failed: {e}")

    return RejectionChoiceResponse(
        session_id=session_id,
        option=option,
        message=message,
        upfront_amount=upfront,
        balance_amount=balance,
    )


# ---------------------------------------------------------------------------
# POST /upload-video
# ---------------------------------------------------------------------------
# Accept one MP4/MOV/WebM file (<=45 MB) from the frontend, store it in S3
# (7-day presigned GET url), and extract up to 5 evenly-spaced JPEG keyframes
# that the caller can then pass into /evaluate via `image_data`.

_VIDEO_ALLOWED_MIME = {
    "video/mp4",
    "video/quicktime",  # .mov
    "video/webm",
    "video/x-matroska",
    "application/octet-stream",  # some mobile browsers send this for .mov
}
_VIDEO_MAX_BYTES = 45 * 1024 * 1024  # keep below the 50 MB request limit
_VIDEO_KEYFRAME_COUNT = 5


@evaluator_router.post("/upload-video")
async def upload_video(
    video: UploadFile = File(..., description="MP4 / MOV / WebM video, max 45 MB"),
    user_phone: str = Form("", max_length=30),
):
    """Store a short appliance video in S3 and return keyframes for analysis.

    Response:
        {
          "video_s3_key": "videos/254.../....mp4",
          "video_url":    "<7-day presigned URL>",
          "keyframes_base64": ["<b64>", ...],
          "frame_count":  5,
          "duration_seconds": 12.3,
          "note": null | "<why frames are missing>"
        }

    The caller should append `keyframes_base64` to `image_data` when calling
    /evaluate so the vision models can factor the video into the assessment.
    Video storage in S3 is best-effort - if S3 is disabled we still return
    keyframes (from a transient temp copy) so the evaluation is not blocked.
    """
    import mimetypes
    import os as _os
    import tempfile
    import uuid as _uuid

    from app.services.video_service import extract_keyframes, frame_to_base64, video_duration_seconds

    mime = (video.content_type or "").lower()
    ext_guess = mimetypes.guess_extension(mime) or ""
    # Trust the filename extension as a fallback signal (browsers often lie about MIME for .mov)
    original_name = video.filename or ""
    _, file_ext = _os.path.splitext(original_name.lower())
    if not file_ext:
        file_ext = ext_guess or ".mp4"
    if mime and mime not in _VIDEO_ALLOWED_MIME and file_ext not in {".mp4", ".mov", ".webm", ".mkv"}:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported video type: {mime or file_ext or 'unknown'}",
        )

    # Read into a temp file, streaming-capped so we don't eat memory.
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=file_ext, prefix="gb_vid_")
    total = 0
    try:
        with _os.fdopen(tmp_fd, "wb") as out:
            while True:
                chunk = await video.read(1024 * 1024)  # 1 MB at a time
                if not chunk:
                    break
                total += len(chunk)
                if total > _VIDEO_MAX_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Video exceeds max size of {_VIDEO_MAX_BYTES // (1024*1024)} MB",
                    )
                out.write(chunk)
        await video.close()

        # Best-effort: upload original video to S3 (7-day presigned URL)
        video_s3_key: str | None = None
        video_url: str | None = None
        try:
            from app.config import get_settings as _gs
            from app.services.s3_service import s3_client, settings as s3_settings
            _s = _gs()
            if s3_client and _s.aws_s3_bucket:
                safe_phone = "".join(
                    c for c in (user_phone or "anonymous")
                    if c.isalnum() or c in "+-_"
                ) or "anonymous"
                ts = int(datetime.now(timezone.utc).timestamp())
                key = f"videos/{safe_phone}/{ts}_{_uuid.uuid4().hex[:10]}{file_ext}"
                content_type = mime or "video/mp4"
                with open(tmp_path, "rb") as fh:
                    s3_client.put_object(
                        Bucket=_s.aws_s3_bucket,
                        Key=key,
                        Body=fh.read(),
                        ContentType=content_type,
                    )
                try:
                    url = s3_client.generate_presigned_url(
                        "get_object",
                        Params={"Bucket": _s.aws_s3_bucket, "Key": key},
                        ExpiresIn=7 * 24 * 3600,
                    )
                    if f".s3.{_s.aws_region}.amazonaws.com" not in url:
                        url = url.replace(
                            ".s3.amazonaws.com",
                            f".s3.{_s.aws_region}.amazonaws.com",
                        )
                    video_url = url
                except Exception as e:
                    logger.warning(f"upload-video: presign failed: {e}")
                video_s3_key = key
                logger.info(f"upload-video: stored {key} ({total} bytes)")
        except Exception as e:
            logger.warning(f"upload-video: S3 store failed: {e}")

        # Extract keyframes (best-effort)
        duration = video_duration_seconds(tmp_path)
        frames = extract_keyframes(tmp_path, count=_VIDEO_KEYFRAME_COUNT)
        note: str | None = None
        if not frames:
            note = (
                "Video stored for human review; automatic keyframe extraction "
                "was unavailable (ffmpeg missing or corrupt input)."
            )

        return {
            "video_s3_key": video_s3_key,
            "video_url": video_url,
            "keyframes_base64": [frame_to_base64(b) for b in frames],
            "frame_count": len(frames),
            "duration_seconds": duration,
            "note": note,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.opt(exception=True).error(f"upload-video failed: {e}")
        raise HTTPException(status_code=500, detail="upload-video failed")
    finally:
        try:
            _os.remove(tmp_path)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# POST /{session_id}/counter
# NEGOTIATION PAUSED -- returning direct price only
# ---------------------------------------------------------------------------
# @evaluator_router.post("/{session_id}/counter", response_model=CounterResponse)
# def counter_offer(session_id: str, req: CounterRequest, db: Session = Depends(get_db)):
#     """Process a seller counter-offer against an existing valuation session."""
#     try:
#         # 1. Load valuation session
#         vs = db.query(ValuationSession).filter(ValuationSession.id == session_id).first()
#         if not vs:
#             raise HTTPException(status_code=404, detail=f"Valuation session '{session_id}' not found.")
#
#         # 2. Check session is not already finalized
#         if vs.decision in ("accept", "decline"):
#             raise HTTPException(
#                 status_code=409,
#                 detail=f"Session already finalized with decision '{vs.decision}'.",
#             )
#
#         # 3. Load pricing policy for negotiation params
#         policy = _load_policy(vs.category, db)
#         policy_data = _policy_to_data(policy)
#
#         # 4. Determine current negotiation state
#         rounds = (
#             db.query(NegotiationRound)
#             .filter(NegotiationRound.valuation_session_id == session_id)
#             .order_by(NegotiationRound.round_number.desc())
#             .all()
#         )
#
#         last_system_offer = vs.opening_offer
#         current_round = 0
#         for r in rounds:
#             if r.actor == "system":
#                 last_system_offer = r.offer_amount
#                 break
#         current_round = len(rounds)
#
#         state = NegotiationState(
#             current_round=current_round,
#             previous_system_offer=last_system_offer,
#             acquisition_ceiling=vs.acquisition_ceiling,
#             walkaway_limit=vs.walkaway_limit,
#         )
#
#         # 5. Record seller's counter as a round
#         seller_round = NegotiationRound(
#             valuation_session_id=session_id,
#             round_number=current_round + 1,
#             actor="seller",
#             offer_amount=req.seller_counter,
#             ceiling_at_time=vs.acquisition_ceiling,
#             decision="counter",
#             reason=f"Seller counter-offer of KES {req.seller_counter:,.0f}",
#         )
#         db.add(seller_round)
#
#         # 6. Decision ledger: counter_received
#         db.add(DecisionLedger(
#             valuation_session_id=session_id,
#             event_type="counter_received",
#             actor="seller",
#             data={"seller_counter": req.seller_counter, "round": current_round + 1},
#         ))
#
#         # 7. Run negotiation engine
#         neg_result = process_counter(
#             seller_counter=req.seller_counter,
#             state=state,
#             max_negotiation_rounds=policy_data.max_negotiation_rounds,
#             round_step_pct=policy_data.round_step_pct,
#         )
#
#         # 8. Record system's response as a round
#         system_round = NegotiationRound(
#             valuation_session_id=session_id,
#             round_number=neg_result.round_number + 1,  # after seller's
#             actor="system",
#             offer_amount=neg_result.system_offer,
#             ceiling_at_time=vs.acquisition_ceiling,
#             decision=neg_result.decision,
#             reason=neg_result.reason,
#         )
#         db.add(system_round)
#
#         # 9. Decision ledger: system response
#         event_type = {
#             "accept": "accepted",
#             "counter": "counter_offered",
#             "decline": "declined",
#         }.get(neg_result.decision, neg_result.decision)
#
#         db.add(DecisionLedger(
#             valuation_session_id=session_id,
#             event_type=event_type,
#             actor="system",
#             data={
#                 "system_offer": neg_result.system_offer,
#                 "seller_counter": req.seller_counter,
#                 "round": neg_result.round_number,
#                 "decision": neg_result.decision,
#             },
#         ))
#
#         # 10. Update session decision if finalized
#         if neg_result.decision in ("accept", "decline"):
#             vs.decision = neg_result.decision
#             vs.decision_reason = neg_result.reason
#
#         db.commit()
#
#         logger.info(
#             f"Counter processed: session={session_id}, "
#             f"seller={req.seller_counter}, decision={neg_result.decision}, "
#             f"system_offer={neg_result.system_offer}"
#         )
#
#         return CounterResponse(
#             round_number=neg_result.round_number,
#             decision=neg_result.decision,
#             system_offer=neg_result.system_offer,
#             ceiling=neg_result.ceiling,
#             reason=neg_result.reason,
#             rounds_remaining=neg_result.rounds_remaining,
#         )
#
#     except HTTPException:
#         raise
#     except Exception as e:
#         db.rollback()
#         logger.error(f"Counter processing failed: {e}", exc_info=True)
#         raise HTTPException(status_code=500, detail=f"Counter processing failed: {e}")


# ---------------------------------------------------------------------------
# POST /notify-pickup  (MUST be above /{session_id} wildcard)
# ---------------------------------------------------------------------------
NEWTON_PHONE = "254715284353"  # Newton's WhatsApp number


@evaluator_router.post("/notify-pickup", response_model=PickupNotifyResponse)
def notify_pickup(req: PickupNotifyRequest, db: Session = Depends(get_db)):
    """Save a pickup request and return a WhatsApp deep-link to notify Newton."""
    try:
        pickup = PickupRequest(
            valuation_session_id=req.valuation_session_id,
            seller_name=req.seller_name,
            seller_phone=req.seller_phone,
            appliance_description=req.appliance_description,
            condition_grade=req.condition_grade,
            agreed_price=req.agreed_price,
            pickup_address=req.pickup_address,
            preferred_day=req.preferred_day,
            photo_count=req.photo_count,
            status="pending",
        )
        db.add(pickup)
        db.commit()
        db.refresh(pickup)

        # The market the deal was made in: its currency, and the WhatsApp line
        # its pickups go to. Kenya is unchanged (and the default when the
        # request names no evaluation).
        pickup_country, pickup_currency = "KE", "KES"
        if req.valuation_session_id:
            deal = (
                db.query(ValuationSession)
                .filter(ValuationSession.id == req.valuation_session_id)
                .first()
            )
            if deal is not None:
                pickup_country = normalise_country(deal.country)
                pickup_currency = str(
                    deal.currency_code or get_currency_config(pickup_country)["code"]
                )
        pickup_line = PICKUP_WHATSAPP.get(pickup_country) or NEWTON_PHONE

        # Build WhatsApp deep-link message
        price_str = f"{pickup_currency} {req.agreed_price:,.0f}" if req.agreed_price else "TBD"
        msg = (
            f"\U0001f7e2 *NEW PICKUP REQUEST #{pickup.id}*\n\n"
            f"\U0001f4e6 *Item:* {req.appliance_description}\n"
            f"\U0001f464 *Seller:* {req.seller_name}\n"
            f"\U0001f4de *Phone:* {req.seller_phone}\n"
            f"\U0001f4b0 *Agreed Price:* {price_str}\n"
            f"\U0001f4cd *Address:* {req.pickup_address}\n"
            f"\U0001f4c5 *Preferred Day:* {req.preferred_day or 'Any'}\n"
            f"\U0001f4f8 *Photos:* {req.photo_count}\n"
            f"\u2b50 *Condition:* {grade_label(req.condition_grade) or 'not given'}"
        )
        import urllib.parse
        wa_link = f"https://wa.me/{pickup_line}?text={urllib.parse.quote(msg)}"

        logger.info(
            f"Pickup request #{pickup.id} created for {req.seller_name} ({pickup_country})"
        )

        return PickupNotifyResponse(
            id=pickup.id,
            status="pending",
            whatsapp_link=wa_link,
            message=(
                "Pickup request saved. Newton has been notified." if pickup_country == "KE"
                else "Pickup request saved. Our team has been notified."
            ),
        )
    except Exception as e:
        logger.error(f"Pickup notification failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# GET /pickup-requests  (MUST be above /{session_id} wildcard)
# ---------------------------------------------------------------------------
@evaluator_router.get("/pickup-requests")
def list_pickup_requests(
    status: str = "pending",
    db: Session = Depends(get_db),
    _: bool = Depends(verify_admin_key),
):
    """List pickup requests, filtered by status.

    Admin key required (Sep 2026). This returned every seller's name, phone
    and pickup address to anyone on the internet: nginx proxies /tradein/
    publicly and the route had no gate. Nothing in this repository calls it.
    """
    q = db.query(PickupRequest)
    if status != "all":
        q = q.filter(PickupRequest.status == status)
    pickups = q.order_by(PickupRequest.created_at.desc()).all()
    return [
        {
            "id": p.id,
            "seller_name": p.seller_name,
            "seller_phone": p.seller_phone,
            "appliance": p.appliance_description,
            "agreed_price": p.agreed_price,
            "pickup_address": p.pickup_address,
            "preferred_day": p.preferred_day,
            "status": p.status,
            "created_at": str(p.created_at) if p.created_at else None,
        }
        for p in pickups
    ]


# ---------------------------------------------------------------------------
# GET /related-products  (MUST be above /{session_id} wildcard)
# ---------------------------------------------------------------------------
_CATEGORY_MAP = {
    "refrigerator": ["REFRIGERATORS"],
    "fridge": ["REFRIGERATORS"],
    "washing_machine": ["Washing Machine"],
    "washer": ["Washing Machine"],
    "tv": ["TV & Home Entertainment"],
    "television": ["TV & Home Entertainment"],
    "cooker": ["COOKERS"],
    "stove": ["COOKERS"],
    "microwave": ["MICROWAVE"],
    "freezer": ["FREEZER"],
    "chiller": ["CHILLERS"],
    "laptop": ["Computers & Laptops"],
    "computer": ["Computers & Laptops"],
}


@evaluator_router.get("/related-products", response_model=list[RelatedProductOut])
def get_related_products(
    category: str = "",
    limit: int = 6,
    db: Session = Depends(get_db),
):
    """Return related products from our Shopify inventory."""
    results: list[RelatedProductOut] = []

    # Map evaluator category to Shopify product_type
    shopify_types = _CATEGORY_MAP.get(category.lower().strip(), [])

    # Same-category products first
    if shopify_types:
        same_cat = (
            db.query(ShopifyProduct)
            .filter(
                ShopifyProduct.is_active.is_(True),
                ShopifyProduct.available.is_(True),
                ShopifyProduct.product_type.in_(shopify_types),
            )
            .order_by(ShopifyProduct.price.asc())
            .limit(limit)
            .all()
        )
        for p in same_cat:
            results.append(RelatedProductOut(
                title=p.title,
                price=p.price,
                compare_at_price=p.compare_at_price,
                image_url=p.image_url,
                product_url=p.product_url,
                product_type=p.product_type,
                available=p.available,
            ))

    # Fill remaining with popular items from other categories
    remaining = limit - len(results)
    if remaining > 0:
        existing_ids = {r.title for r in results}
        other = (
            db.query(ShopifyProduct)
            .filter(
                ShopifyProduct.is_active.is_(True),
                ShopifyProduct.available.is_(True),
            )
            .order_by(ShopifyProduct.price.asc())
            .limit(remaining + len(results))  # fetch extra to skip dupes
            .all()
        )
        for p in other:
            if p.title not in existing_ids and len(results) < limit:
                results.append(RelatedProductOut(
                    title=p.title,
                    price=p.price,
                    compare_at_price=p.compare_at_price,
                    image_url=p.image_url,
                    product_url=p.product_url,
                    product_type=p.product_type,
                    available=p.available,
                ))

    return results


# ---------------------------------------------------------------------------
# POST /expert-feedback  (MUST be above /{session_id} wildcard)
# ---------------------------------------------------------------------------
@evaluator_router.post("/expert-feedback", response_model=ExpertFeedbackResponse)
def submit_expert_feedback(
    req: ExpertFeedbackRequest,
    db: Session = Depends(get_db),
    staff: Staff | None = Depends(staff_or_none),
):
    """Submit expert pricing feedback for a valuation session.

    Used by experienced sales agents during pilot phase to teach the AI.

    This route carries no auth, and its answer names the engine's figure for
    the evaluation (``system_price``). For an evaluation that went to a person
    the customer was shown no figure, so the answer leaves it out unless the
    caller is staff (a session or the admin key). It is stored either way.
    """
    try:
        # Look up the valuation session to get product details
        vs = db.query(ValuationSession).filter(
            ValuationSession.id == req.valuation_session_id
        ).first()

        system_price = None
        category = None
        brand = None
        model_name = None
        condition = None
        age = None
        images = None

        if vs:
            system_price = vs.opening_offer
            category = vs.category
            brand = vs.brand
            model_name = vs.model
            condition = vs.condition_grade
            age = vs.age_years
            images = vs.defects  # JSON field that may contain image refs

        price_diff = (req.expert_price - system_price) if system_price else None

        feedback = ExpertPriceFeedback(
            valuation_session_id=req.valuation_session_id,
            expert_name=req.expert_name,
            expert_price=req.expert_price,
            expert_reasoning=req.expert_reasoning,
            product_category=category,
            brand=brand,
            model=model_name,
            condition_grade=condition,
            age_years=age,
            system_price=system_price,
            price_difference=price_diff,
            images_json=images,
            specs_json={
                "category": category,
                "brand": brand,
                "model": model_name,
                "condition": condition,
                "age_years": age,
            },
        )
        db.add(feedback)
        db.commit()
        db.refresh(feedback)

        logger.info(
            f"Expert feedback: session={req.valuation_session_id}, "
            f"expert={req.expert_name}, price={req.expert_price}, "
            f"system={system_price}, diff={price_diff}"
        )

        figure_visible = isinstance(staff, Staff) or (
            vs is not None and outcome_service.engine_figure_was_shown(db, vs)
        )
        return ExpertFeedbackResponse(
            id=feedback.id,
            valuation_session_id=req.valuation_session_id,
            expert_name=req.expert_name,
            expert_price=req.expert_price,
            system_price=system_price if figure_visible else None,
            price_difference=price_diff if figure_visible else None,
            message=f"Thank you! Your pricing expertise has been recorded and will help improve future valuations.",
        )

    except Exception as e:
        db.rollback()
        logger.error(f"Expert feedback failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# GET /expert-feedback/{session_id}  (MUST be above /{session_id} wildcard)
# ---------------------------------------------------------------------------
@evaluator_router.get("/expert-feedback/{session_id}")
def get_expert_feedback(
    session_id: str,
    db: Session = Depends(get_db),
    staff: Staff | None = Depends(staff_or_none),
):
    """Retrieve expert feedback for a specific valuation session. The engine's
    figure is left out for an evaluation that went to a person, unless the
    caller is staff (see submit_expert_feedback)."""
    feedbacks = db.query(ExpertPriceFeedback).filter(
        ExpertPriceFeedback.valuation_session_id == session_id
    ).all()
    figure_visible = isinstance(staff, Staff)
    if not figure_visible and feedbacks:
        vs = db.query(ValuationSession).filter(ValuationSession.id == session_id).first()
        figure_visible = vs is not None and outcome_service.engine_figure_was_shown(db, vs)

    return [
        {
            "id": f.id,
            "expert_name": f.expert_name,
            "expert_price": f.expert_price,
            "expert_reasoning": f.expert_reasoning,
            "system_price": f.system_price if figure_visible else None,
            "price_difference": f.price_difference if figure_visible else None,
            "created_at": str(f.created_at),
        }
        for f in feedbacks
    ]


# ---------------------------------------------------------------------------
# GET /inventory-stats  (MUST be above /{session_id} wildcard)
# ---------------------------------------------------------------------------
@evaluator_router.get("/inventory-stats", response_model=InventoryStatsOut)
def get_inventory_stats(db: Session = Depends(get_db)):
    """Return summary of Shopify inventory in our DB."""
    from sqlalchemy import func as sqla_func

    total = db.query(ShopifyProduct).filter(ShopifyProduct.is_active.is_(True)).count()

    # Count by category
    cats = (
        db.query(ShopifyProduct.product_type, sqla_func.count())
        .filter(ShopifyProduct.is_active.is_(True))
        .group_by(ShopifyProduct.product_type)
        .all()
    )
    by_category = {cat or "Unknown": cnt for cat, cnt in cats}

    # Last scrape time
    latest = (
        db.query(sqla_func.max(ShopifyProduct.last_seen_at))
        .filter(ShopifyProduct.is_active.is_(True))
        .scalar()
    )

    return InventoryStatsOut(
        total_active=total,
        by_category=by_category,
        last_scrape=str(latest) if latest else None,
    )


# ---------------------------------------------------------------------------
# GET /{session_id}  — WILDCARD: must be LAST
# ---------------------------------------------------------------------------
@evaluator_router.get("/{session_id}", response_model=SessionDetailResponse)
def get_session_detail(
    session_id: str,
    db: Session = Depends(get_db),
    staff: Staff | None = Depends(staff_or_none),
):
    """Retrieve a valuation session with its negotiation rounds and ledger.

    This route carries no auth: the customer's browser holds the session id.
    So an evaluation that went to a person comes back WITHOUT the engine's
    guide figure (the money fields are null, the rounds and ledger are empty,
    the reason is the plain customer message). Staff read the full record with
    a staff session or the admin key in the X-Admin-Key header, or on the
    evaluations page.
    """
    vs = db.query(ValuationSession).filter(ValuationSession.id == session_id).first()
    if not vs:
        raise HTTPException(status_code=404, detail=f"Valuation session '{session_id}' not found.")
    if not isinstance(staff, Staff) and not outcome_service.engine_figure_was_shown(db, vs):
        return SessionDetailResponse(
            session_id=vs.id,
            trade_in_session_id=vs.trade_in_session_id,
            category=vs.category,
            brand=vs.brand,
            model=vs.model,
            age_years=vs.age_years,
            condition_grade=vs.condition_grade,
            condition_score=vs.condition_score,
            defects=vs.defects,
            seller_asking_price=vs.seller_asking_price,
            image_quality_score=vs.image_quality_score,
            risk_score=vs.risk_score,
            retail_price=None,
            estimated_resale_value=None,
            confidence_score=vs.confidence_score,
            acquisition_ceiling=None,
            opening_offer=None,
            walkaway_limit=None,
            decision=vs.decision,
            decision_reason=_customer_reason(vs.decision, vs.decision_reason, False),
            pricing_policy_snapshot=None,
            comparable_data=None,
            created_at=str(vs.created_at) if vs.created_at else None,
            negotiation_rounds=[],
            decision_ledger=[],
        )

    rounds = (
        db.query(NegotiationRound)
        .filter(NegotiationRound.valuation_session_id == session_id)
        .order_by(NegotiationRound.round_number)
        .all()
    )

    ledger = (
        db.query(DecisionLedger)
        .filter(DecisionLedger.valuation_session_id == session_id)
        .order_by(DecisionLedger.created_at)
        .all()
    )

    return SessionDetailResponse(
        session_id=vs.id,
        trade_in_session_id=vs.trade_in_session_id,
        category=vs.category,
        brand=vs.brand,
        model=vs.model,
        age_years=vs.age_years,
        condition_grade=vs.condition_grade,
        condition_score=vs.condition_score,
        defects=vs.defects,
        seller_asking_price=vs.seller_asking_price,
        image_quality_score=vs.image_quality_score,
        risk_score=vs.risk_score,
        retail_price=vs.retail_price,
        estimated_resale_value=vs.estimated_resale_value,
        confidence_score=vs.confidence_score,
        acquisition_ceiling=vs.acquisition_ceiling,
        opening_offer=vs.opening_offer,
        walkaway_limit=vs.walkaway_limit,
        decision=vs.decision,
        decision_reason=vs.decision_reason,
        pricing_policy_snapshot=vs.pricing_policy_snapshot,
        comparable_data=vs.comparable_data,
        created_at=str(vs.created_at) if vs.created_at else None,
        negotiation_rounds=[
            NegotiationRoundOut(
                round_number=r.round_number,
                actor=r.actor,
                offer_amount=r.offer_amount,
                ceiling_at_time=r.ceiling_at_time,
                decision=r.decision,
                reason=r.reason,
                created_at=str(r.created_at) if r.created_at else "",
            )
            for r in rounds
        ],
        decision_ledger=[
            DecisionLedgerOut(
                event_type=entry.event_type,
                actor=entry.actor,
                data=entry.data,
                created_at=str(entry.created_at) if entry.created_at else "",
            )
            for entry in ledger
        ],
    )


# ---------------------------------------------------------------------------
# POST /model-lookup
# ---------------------------------------------------------------------------
from pydantic import BaseModel as PydanticBaseModel


class ModelLookupRequest(PydanticBaseModel):
    image_data: str  # base64 data URL of model label photo
    typed_model: str = ""
    category: str = ""
    brand: str = ""


class ModelLookupResponse(PydanticBaseModel):
    model_verified: bool = False
    model_number: str | None = None
    # Brand as printed on the label; None when nothing was read. The wizard
    # uses it in place of asking the customer to pick a brand.
    brand: str | None = None
    specs_summary: str | None = None
    retail_price: float | None = None
    release_year: int | None = None


def _label_text(value: Any, limit: int = 100) -> str | None:
    """Model output read off a photo: plain text only, or None for 'nothing'."""
    if value is None:
        return None
    text = str(value).replace("<", "").replace(">", "").strip()[:limit]
    return None if text.lower() in ("", "null", "none", "unknown", "n/a") else text


@evaluator_router.post("/model-lookup", response_model=ModelLookupResponse)
def model_lookup(req: ModelLookupRequest):
    """
    Accept a photo of a model label, OCR the model number,
    and look up specs, retail price, and release date.
    """
    try:
        from greenbay_ai_evaluator.services.vision_service import analyze_model_label

        result = analyze_model_label(
            image_data=req.image_data,
            typed_model=req.typed_model,
            category=req.category,
            brand=req.brand,
        )

        logger.info(
            f"Model lookup: typed={req.typed_model}, "
            f"verified={result.get('model_verified')}, "
            f"found={result.get('model_number')}"
        )

        return ModelLookupResponse(
            model_verified=result.get("model_verified", False),
            model_number=result.get("model_number"),
            brand=_label_text(result.get("brand_from_label")),
            specs_summary=result.get("specs_summary"),
            retail_price=result.get("retail_price"),
            release_year=result.get("release_year"),
        )

    except Exception as e:
        logger.warning(f"Model lookup failed (non-critical): {e}")
        # Non-critical endpoint: return unverified response
        return ModelLookupResponse(
            model_verified=False,
            model_number=req.typed_model or None,
            specs_summary=None,
        )

