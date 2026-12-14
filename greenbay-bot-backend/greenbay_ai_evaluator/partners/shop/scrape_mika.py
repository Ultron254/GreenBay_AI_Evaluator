"""Read the Mika catalogue (mikaappliances.com) for the swap-credit shop.

mikaappliances.com is a Meteor + React site. Its product and category pages
load their data from the site's public GraphQL endpoint (``/graphql``), the
same request every visitor's browser makes. We use those same two queries:

* ``product(slug)`` for each product listed in the public sitemap
  (``/sitemap.xml``), for the full record once a day;
* ``category(category)`` for each top-level category, for hourly prices and
  stock without touching every product.

Allan approved reading the site this way on 14 Dec 2026. Polite by design:
one request at a time, a clear User-Agent, a pause between requests and a
timeout on each. A failed or short read never replaces a good file.

Run by hand:  python -m greenbay_ai_evaluator.partners.shop.scrape_mika [out.json]
"""

from __future__ import annotations

import html
import logging
import re
import sys
import time
import zlib
from datetime import date, datetime, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from greenbay_ai_evaluator.partners.shop.scrape_visionplus import write_if_good as _write_if_good

logger = logging.getLogger(__name__)

SOURCE = "https://mikaappliances.com"
GRAPHQL = f"{SOURCE}/graphql"
USER_AGENT = "GreenBay-Swap-Catalogue/1.0 (+https://greenbay.market)"
TIMEOUT = 25
DELAY = 0.4
MIN_PRODUCTS = 10

BUNDLED = Path(__file__).resolve().parent / "data" / "mika.json"

_PRODUCT_Q = """query product($slug: String!) { product(slug: $slug) {
  categories { name } id name images { src } sale_price regular_price short_description
  collection warranty_period sku slug status stock_quantity date_on_sale_from date_on_sale_to
  meta_data { key value } } }"""
_CATEGORY_Q = """query category($category: String!) { category(category: $category) {
  slug sku stock_quantity sale_price regular_price date_on_sale_from date_on_sale_to } }"""

# The top-level groups in Mika's own data ("lda" = large appliances,
# "sda-primary", "mda", ...). The shop files each product under its type one
# level down (Fridges, Kettles, Hoods); catalogue.MENUS groups the types.
_ROOT_NAMES = {"lda": "Large appliances", "sda": "Small appliances", "sda-primary": "Small appliances",
               "sda-secondary": "Small appliances", "mda": "Medium appliances",
               "seasonal-appliances": "Seasonal appliances", "built-in-range": "Built-in range",
               "commercial-appliances": "Commercial appliances"}


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    return s


def _gql(session: requests.Session, query: str, variables: dict):
    for attempt in (1, 2):
        try:
            resp = session.post(GRAPHQL, json={"query": query, "variables": variables}, timeout=TIMEOUT)
            if resp.status_code >= 500 and attempt == 1:
                time.sleep(3)
                continue
            resp.raise_for_status()
            body = resp.json()
            if body.get("errors") and not body.get("data"):
                raise RuntimeError(str(body["errors"])[:200])
            return body.get("data") or {}
        except (requests.Timeout, requests.ConnectionError):
            if attempt == 2:
                raise
            time.sleep(3)
    raise RuntimeError("unreachable")


def product_slugs(session: requests.Session) -> list[str]:
    """Every product the public sitemap lists, in its order."""
    xml = session.get(f"{SOURCE}/sitemap.xml", timeout=TIMEOUT)
    xml.raise_for_status()
    seen, out = set(), []
    for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml.text):
        m = re.match(r"https?://(?:www\.)?mikaappliances\.com/product/([^/?#]+)", loc)
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            out.append(m.group(1))
    return out


def _cat_id(slug: str) -> int:
    return zlib.crc32(slug.encode("utf-8")) & 0x7FFFFFFF


def _cat_slug(name: str) -> str:
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9]+", "-", (name or "").lower())).strip("-")


def _cat_label(name: str) -> str:
    """'chest-freezers-(aluminium-inner),-non-inverter' -> 'Chest freezers (aluminium inner), non inverter'."""
    raw = (name or "").strip()
    if raw.lower() in _ROOT_NAMES:
        return _ROOT_NAMES[raw.lower()]
    text = re.sub(r"(?<=\d)l---(?=\d)", "L to ", raw)          # 251l---300l -> 251L to 300l
    text = re.sub(r"(?<=\d)l\b", "L", text)
    text = text.replace("---", " to ").replace("-", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:1].upper() + text[1:]


def _on_sale(raw: dict, today: date | None = None) -> bool:
    sale, regular = raw.get("sale_price"), raw.get("regular_price")
    if not sale or not regular or float(sale) >= float(regular):
        return False
    today = today or date.today()
    try:
        start = date.fromisoformat(str(raw.get("date_on_sale_from"))[:10]) if raw.get("date_on_sale_from") else None
        end = date.fromisoformat(str(raw.get("date_on_sale_to"))[:10]) if raw.get("date_on_sale_to") else None
    except ValueError:
        return True
    return (start is None or start <= today) and (end is None or today <= end)


def _prices(raw: dict, today: date | None = None) -> dict:
    regular = float(raw["regular_price"]) if raw.get("regular_price") else None
    if _on_sale(raw, today):
        price, was = float(raw["sale_price"]), regular
    else:
        price, was = regular or (float(raw["sale_price"]) if raw.get("sale_price") else None), None
    qty = raw.get("stock_quantity")
    in_stock = bool(qty and int(qty) > 0)
    return {"price": price, "was_price": was, "on_sale": was is not None,
            "in_stock": in_stock, "stock_status": "In stock" if in_stock else "Out of stock"}


def _bullets(short_html: str) -> tuple[str, list[dict]]:
    """Intro line and the feature bullets Mika's product page shows."""
    soup = BeautifulSoup(short_html or "", "html.parser")
    rows = []
    for li in soup.find_all("li"):
        strong = li.find("strong")
        txt = re.sub(r"\s+", " ", li.get_text(" ", strip=True)).strip()
        if not txt:
            continue
        if strong:
            key = re.sub(r"\s+", " ", strong.get_text(" ", strip=True)).rstrip(":").strip()
            val = txt[len(key):].lstrip(" :-–—").strip() if txt.startswith(key) else ""
            rows.append({"label": key, "value": val} if val else {"label": "", "value": txt})
        else:
            rows.append({"label": "", "value": txt})
    intro = ""
    for p in soup.find_all("p"):
        t = p.get_text(" ", strip=True)
        if t and len(t) > 30:
            intro = t
            break
    return intro, rows


def item_code(raw: dict) -> str:
    """Mika's own item code (HAFRMI038): in meta_data, and at the end of the slug."""
    for m in raw.get("meta_data") or []:
        if isinstance(m, dict) and m.get("key") == "item_code" and m.get("value"):
            return str(m["value"]).strip().upper()
    tail = str(raw.get("slug") or "").rsplit("-", 1)[-1]
    return tail.upper() if re.fullmatch(r"[A-Za-z]{4,}\d{2,}", tail) else str(raw.get("slug") or "")


def product_id(raw: dict) -> int:
    """A stable number for a product. Most Mika records carry no numeric id,
    so it is derived from the item code, which does not change with the name."""
    return zlib.crc32(item_code(raw).encode("utf-8")) & 0x7FFFFFFF


_OLD_UPLOAD = re.compile(r"^https?://(?:www\.)?mikaappliances\.com/wp-content/uploads/(?:[^/]+/)*([^/?#]+)$", re.I)
MEDIA = "https://media.mikaappliances.com/file/linesman/product-image/"


def _image_url(src: str) -> str:
    """Older records point at mikaappliances.com/wp-content/uploads/..., which
    now returns the site's web page, not a picture; the same file is on
    Mika's media host."""
    m = _OLD_UPLOAD.match(src or "")
    return MEDIA + m.group(1) if m else src


def _is_image(session: requests.Session, url: str) -> bool:
    try:
        r = session.head(url, timeout=10, allow_redirects=True)
        return r.ok and r.headers.get("content-type", "").startswith("image/")
    except requests.RequestException:
        return False


def _product(raw: dict) -> dict:
    names = [c.get("name") for c in raw.get("categories") or [] if isinstance(c, dict) and c.get("name")]
    # The product's type, below Mika's lda/sda/mda roots (one level: the
    # third, "Tmf, invtr", is Mika's internal jargon).
    shop_path = [n for n in names if n.lower() not in _ROOT_NAMES][:1] or names[:1]
    cats = [{"id": _cat_id(_cat_slug(n)), "name": _cat_label(n), "slug": _cat_slug(n)} for n in shop_path]
    intro, bullets = _bullets(raw.get("short_description") or "")
    model = (raw.get("sku") or "").strip()
    meta = {m.get("key"): m.get("value") for m in raw.get("meta_data") or [] if m.get("key")}
    specs = [{"label": "Model", "value": model}] if model else []
    if raw.get("warranty_period") or meta.get("warranty_period"):
        specs.append({"label": "Warranty", "value": str(raw.get("warranty_period") or meta["warranty_period"])})
    # Plain "Key: value" lines are the specs (Net capacity: 280Litres, Power:
    # 276 W); the bold-led lines are features and stay in the highlights.
    for b in bullets:
        m = re.match(r"^([^:]{2,40}):\s*(.{1,80})$", b["value"]) if not b["label"] else None
        if m:
            specs.append({"label": m.group(1).strip(), "value": m.group(2).strip()})
    dims = [x for x in specs if re.search(r"dimension|size|weight", x["label"], re.I)]
    srcs = [i["src"] for i in raw.get("images") or [] if isinstance(i, dict) and i.get("src")]
    images = [_image_url(u) for u in srcs]
    moved = [_image_url(u) for u in srcs if _image_url(u) != u]
    return {
        "id": product_id(raw),
        "item_code": item_code(raw),
        "slug": raw.get("slug"),
        "name": html.unescape(re.sub(r"\s+", " ", raw.get("name") or "")).strip(),
        "model": model,
        "categories": cats,
        "root": (names[0].lower() if names else ""),
        **_prices(raw),
        "currency": "KES",
        "currency_prefix": "KSh ",
        "url": f"{SOURCE}/product/{raw.get('slug')}",
        "image": images[0] if images else None,
        "thumbnail": images[0] if images else None,
        "gallery": images,
        "summary": intro,
        "highlights": bullets,
        "specs": specs,
        "dimensions": dims,
        "tags": [str(raw["collection"])] if raw.get("collection") else [],
        "_moved_images": moved,
    }


def _category_tree(products: list[dict]) -> list[dict]:
    """Two levels, from the paths the products carry."""
    out, seen = [], set()
    for p in products:
        cats = p.get("categories") or []
        for depth, c in enumerate(cats[:2]):
            if c["id"] in seen:
                continue
            seen.add(c["id"])
            parent = cats[0]["id"] if depth == 1 else 0
            out.append({"id": c["id"], "parent": parent, "name": c["name"], "slug": c["slug"], "count": 0})
    return out


def scrape() -> dict:
    session = _session()
    slugs = product_slugs(session)
    products = []
    for slug in slugs:
        time.sleep(DELAY)
        try:
            rows = (_gql(session, _PRODUCT_Q, {"slug": slug}).get("product")) or []
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Mika product read failed {slug}: {e}")
            continue
        for raw in [r for r in rows if isinstance(r, dict)][:1]:
            if not raw.get("slug") or not raw.get("name") or (raw.get("status") and raw["status"] != "publish"):
                continue
            try:
                item = _product(raw)
                if item["root"] == "test" or any(c["slug"] == "test" for c in item["categories"]):
                    continue  # Mika's own test listings
                if any(x["id"] == item["id"] for x in products):
                    continue
                products.append(item)
            except Exception as e:  # noqa: BLE001  one odd record never sinks the read
                logger.warning(f"Mika product skipped {slug}: {e}")
    # Keep only photos that load: links moved off the old uploads folder are
    # checked once per read (Mika's own media links are trusted).
    for item in products:
        moved = item.pop("_moved_images", [])
        bad = set()
        for u in moved:
            time.sleep(DELAY / 2)
            if not _is_image(session, u):
                bad.add(u)
        if bad:
            item["gallery"] = [u for u in item["gallery"] if u not in bad]
            item["image"] = item["thumbnail"] = (item["gallery"][0] if item["gallery"] else None)
    return {
        "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": SOURCE,
        "platform": "Meteor storefront, public GraphQL (/graphql)",
        "categories": _category_tree(products),
        "products": products,
    }


_LIVE_KEYS = ("price", "was_price", "on_sale", "in_stock", "stock_status")


def quick_update(data: dict) -> dict | None:
    """Prices and stock from one request per top-level category. None when a
    product cannot be matched, so the caller runs a full read instead."""
    old = data.get("products") or []
    roots = sorted({p.get("root") for p in old if p.get("root")})
    if not old or not roots:
        return None
    session = _session()
    live: dict[str, dict] = {}
    for root in roots:
        rows = _gql(session, _CATEGORY_Q, {"category": root}).get("category") or []
        for r in rows:
            if isinstance(r, dict) and r.get("slug"):
                live[r["slug"]] = r
        time.sleep(DELAY)
    if any(p.get("slug") not in live for p in old):
        return None
    products = [{**p, **_prices(live[p["slug"]])} for p in old]
    return {**data, "products": products,
            "stock_checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def live_stock(product_id: int) -> bool | None:
    """Is one product in stock on mikaappliances.com right now? None when the
    site cannot be reached (the caller then falls back to the catalogue)."""
    from greenbay_ai_evaluator.partners.shop import catalogue

    p = catalogue.get_product("mika", product_id)
    if not p or not p.get("slug"):
        return None
    try:
        resp = requests.post(GRAPHQL, json={"query": _CATEGORY_Q.replace("category(category: $category)", "product(slug: $category)")
                                            .replace("query category", "query product"),
                                            "variables": {"category": p["slug"]}},
                             headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, timeout=6)
        resp.raise_for_status()
        rows = [r for r in (resp.json().get("data") or {}).get("product") or [] if isinstance(r, dict)]
        if not rows:
            return False
        return _prices(rows[0])["in_stock"]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Mika live stock check failed for {product_id}: {e}")
        return None


def write_if_good(data: dict, out: Path) -> bool:
    if len(data.get("products") or []) < MIN_PRODUCTS:
        logger.warning(f"Mika read too small ({len(data.get('products') or [])}); keeping {out}")
        return False
    return _write_if_good(data, out)


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO)
    out = Path(argv[1]) if len(argv) > 1 else BUNDLED
    data = scrape()
    ok = write_if_good(data, out)
    print(f"{len(data['products'])} products -> {out} ({'written' if ok else 'NOT written'})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
