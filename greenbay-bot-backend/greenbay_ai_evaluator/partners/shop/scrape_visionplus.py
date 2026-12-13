"""Scrape the Vision Plus catalogue (visionplus.co.ke) for the swap-credit shop.

visionplus.co.ke runs WordPress + WooCommerce, so the public WooCommerce Store
API (``/wp-json/wc/store/v1/products``) lists every published product with
prices, images, categories and attributes. Each product page is then fetched
once for the full specification grid (``.vp2-spec`` key/value cells), which
carries the dimensions and weights the API does not.

Polite by design: one request at a time, a clear User-Agent, a short pause
between requests and a timeout on each. A failed or empty scrape never
replaces a good file.

Run by hand:  python -m greenbay_ai_evaluator.partners.shop.scrape_visionplus [out.json]
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

SOURCE = "https://visionplus.co.ke"
USER_AGENT = "GreenBay-Swap-Catalogue/1.0 (+https://greenbay.market)"
TIMEOUT = 20
DELAY = 0.6
MIN_PRODUCTS = 10  # anything fewer is treated as a broken scrape

BUNDLED = Path(__file__).resolve().parent / "data" / "vision-plus.json"

_MEASURE_RE = re.compile(r"\d\s*(mm|cm|m|kg|kgs|g|in|inch|inches|\"|″)(?![a-z])", re.I)
_DIM_RE = re.compile(r"dimension|weight|depth|height|width|\(\s*w\s*[x×*]|\bw\s*[x×*]\s*d|package size|product size|net size", re.I)


def _text(value: str) -> str:
    """HTML entities and tags out, whitespace folded."""
    value = re.sub(r"<[^>]+>", " ", value or "")
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def _get(session: requests.Session, url: str, **params):
    """GET with one polite retry after a pause (timeouts and 5xx only)."""
    for attempt in (1, 2):
        try:
            resp = session.get(url, params=params or None, timeout=TIMEOUT)
            if resp.status_code >= 500 and attempt == 1:
                time.sleep(3)
                continue
            resp.raise_for_status()
            return resp
        except (requests.Timeout, requests.ConnectionError):
            if attempt == 2:
                raise
            time.sleep(3)
    raise RuntimeError(f"unreachable: {url}")


def _categories(session: requests.Session) -> list[dict]:
    data = _get(session, f"{SOURCE}/wp-json/wc/store/v1/products/categories", per_page=100).json()
    return [
        {"id": c["id"], "parent": c.get("parent", 0), "name": _text(c["name"]), "slug": c["slug"],
         "count": c.get("count", 0)}
        for c in data
    ]


def _list_products(session: requests.Session) -> list[dict]:
    out: list[dict] = []
    page = 1
    while True:
        resp = _get(session, f"{SOURCE}/wp-json/wc/store/v1/products", per_page=100, page=page)
        batch = resp.json()
        out.extend(batch)
        pages = int(resp.headers.get("X-WP-TotalPages") or 1)
        if page >= pages or not batch:
            break
        page += 1
        time.sleep(DELAY)
    return out


def _short_bullets(short_html: str) -> list[dict]:
    """The '<li><strong>Key:</strong> value</li>' list in the short description."""
    soup = BeautifulSoup(short_html or "", "html.parser")
    rows = []
    for li in soup.find_all("li"):
        strong = li.find("strong")
        txt = li.get_text(" ", strip=True)
        if strong:
            key = strong.get_text(" ", strip=True).rstrip(":").strip()
            val = txt[len(strong.get_text(" ", strip=True)):].lstrip(": ").strip()
            if key and val:
                rows.append({"label": key, "value": val})
        elif txt:
            rows.append({"label": "", "value": txt})
    return rows


def _desc_tables(desc_html: str) -> list[dict]:
    """Label/value rows from the spec tables in the long description."""
    desc_html = re.sub(r"\[/?[a-z_]+[^\]]*\]", " ", html.unescape(desc_html or ""))  # page-builder shortcodes
    soup = BeautifulSoup(desc_html, "html.parser")
    rows = []
    for tr in soup.select("table tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
        cells = [c for c in cells if c]
        if len(cells) >= 2 and len(cells[0]) <= 80:
            rows.append({"label": cells[0].rstrip(":"), "value": " ".join(cells[1:])})
    return rows


def _intro(short_html: str) -> str:
    soup = BeautifulSoup(short_html or "", "html.parser")
    p = soup.find("p")
    return p.get_text(" ", strip=True) if p else ""


def _page_specs(session: requests.Session, url: str) -> tuple[list[dict], str]:
    """Spec grid and a description fallback from the product page."""
    try:
        soup = BeautifulSoup(_get(session, url).text, "html.parser")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Vision Plus page fetch failed {url}: {e}")
        return [], ""
    specs = []
    for cell in soup.select(".vp2-spec"):
        k = cell.select_one(".k")
        v = cell.select_one(".v")
        if k and v:
            specs.append({"label": k.get_text(" ", strip=True), "value": v.get_text(" ", strip=True)})
    if not specs:  # stock WooCommerce "Additional information" table
        for row in soup.select("table.woocommerce-product-attributes tr"):
            th, td = row.find("th"), row.find("td")
            if th and td:
                specs.append({"label": th.get_text(" ", strip=True), "value": td.get_text(" ", strip=True)})
    return specs, ""


def _money(minor: str | None, unit: int) -> float | None:
    if minor in (None, ""):
        return None
    try:
        return int(minor) / (10 ** unit)
    except (TypeError, ValueError):
        return None


def _product(raw: dict, specs: list[dict]) -> dict:
    prices = raw.get("prices") or {}
    unit = int(prices.get("currency_minor_unit") or 0)
    price = _money(prices.get("price"), unit)
    regular = _money(prices.get("regular_price"), unit)
    was = regular if (regular and price and regular > price) else None

    attrs = [
        {"label": _text(a.get("name", "")), "value": ", ".join(_text(t["name"]) for t in a.get("terms", []))}
        for a in raw.get("attributes") or []
    ]
    # The page's spec grid first, then any product attribute and any labelled
    # line of the short description ("Screen size: 32 inch") it did not show.
    # Most Vision Plus pages list the full spec only in that description.
    highlights = _short_bullets(raw.get("short_description", ""))
    full: list[dict] = []
    seen: set[str] = set()
    # Not the long description's tables: on some Vision Plus products they
    # hold another product's spec (a water dispenser's table sits hidden in
    # cooker, fridge and washer descriptions) and visionplus.co.ke never shows
    # them. Mirror only what their product page shows.
    for row in list(specs) + attrs + [h for h in highlights if h["label"]]:
        key = row["label"].lower()
        if key and key not in seen and row["value"]:
            seen.add(key)
            full.append(row)
    dimensions = [s for s in full if _DIM_RE.search(s["label"]) and _MEASURE_RE.search(s["value"])]

    images = raw.get("images") or []
    cats = raw.get("categories") or []
    return {
        "id": raw["id"],
        "slug": raw.get("slug"),
        "name": _text(raw.get("name", "")),
        "model": (raw.get("sku") or "").strip(),
        "categories": [{"id": c["id"], "name": _text(c["name"]), "slug": c["slug"]} for c in cats],
        "price": price,
        "was_price": was,
        "on_sale": bool(raw.get("on_sale")) and was is not None,
        "currency": prices.get("currency_code") or "KES",
        "currency_prefix": html.unescape(prices.get("currency_prefix") or "KSh "),
        "url": raw.get("permalink"),
        "image": images[0]["src"] if images else None,
        "thumbnail": images[0].get("thumbnail") if images else None,
        "gallery": [i["src"] for i in images],
        "summary": _intro(raw.get("short_description", "")),
        "highlights": highlights,
        "specs": full,
        "dimensions": dimensions,
        "in_stock": bool(raw.get("is_in_stock")),
        "stock_status": _text((raw.get("stock_availability") or {}).get("text", "")) or (
            "In stock" if raw.get("is_in_stock") else "Out of stock"),
        "tags": [_text(t["name"]) for t in raw.get("tags") or []],
    }


def scrape(fetch_pages: bool = True) -> dict:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json, text/html"})
    categories = _categories(session)
    time.sleep(DELAY)
    raws = _list_products(session)
    products = []
    for raw in raws:
        specs: list[dict] = []
        if fetch_pages and raw.get("permalink"):
            time.sleep(DELAY)
            specs, _ = _page_specs(session, raw["permalink"])
        products.append(_product(raw, specs))
    return {
        "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": SOURCE,
        "platform": "WooCommerce Store API (wp-json/wc/store/v1)",
        "categories": categories,
        "products": products,
    }


_LIVE_KEYS = ("price", "was_price", "on_sale", "in_stock", "stock_status")


def quick_update(data: dict) -> dict | None:
    """Prices and stock only, from one listing request (no product pages).

    Returns an updated copy of ``data``, or None when the product set itself
    changed (a product added or removed), so the caller runs a full scrape.
    """
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    raws = {r["id"]: r for r in _list_products(session)}
    old = data.get("products") or []
    if not raws or set(raws) != {p.get("id") for p in old}:
        return None
    products = []
    for p in old:
        fresh = _product(raws[p["id"]], [])
        products.append({**p, **{k: fresh[k] for k in _LIVE_KEYS}})
    # scraped_at stays: it dates the full scrape, which still runs daily.
    return {**data, "products": products,
            "stock_checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def live_stock(product_id: int) -> bool | None:
    """Is one product in stock on visionplus.co.ke right now? None when the
    site cannot be reached (the caller then falls back to the catalogue)."""
    try:
        resp = requests.get(f"{SOURCE}/wp-json/wc/store/v1/products/{int(product_id)}",
                            headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, timeout=6)
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        return bool(resp.json().get("is_in_stock"))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Vision Plus live stock check failed for {product_id}: {e}")
        return None


def write_if_good(data: dict, out: Path) -> bool:
    """Atomic write, only when the scrape looks whole."""
    if len(data.get("products") or []) < MIN_PRODUCTS:
        logger.warning(f"Vision Plus scrape too small ({len(data.get('products') or [])}); keeping {out}")
        return False
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(out.parent), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, out)
    return True


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO)
    out = Path(argv[1]) if len(argv) > 1 else BUNDLED
    data = scrape()
    ok = write_if_good(data, out)
    print(f"{len(data['products'])} products -> {out} ({'written' if ok else 'NOT written'})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
