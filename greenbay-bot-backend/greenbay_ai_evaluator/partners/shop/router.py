"""Routes for the partner swap-credit shop.

``GET /tradein/partners/{slug}/shop/products``  categories + products (cached)
``GET /{partner path}/shop``                     the shop page (noindex)
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from greenbay_ai_evaluator.partners.config import get_partner
from greenbay_ai_evaluator.partners.shop import catalogue

FRONTEND_DIR = Path(__file__).resolve().parents[3] / "frontend"
SHOP_PAGE = FRONTEND_DIR / "partner-shop.html"

shop_api_router = APIRouter()   # mounted under /tradein
shop_page_router = APIRouter()  # mounted at the site root


@shop_api_router.get("/partners/{slug}/shop/products")
def shop_products(slug: str):
    if get_partner(slug) is None:
        raise HTTPException(404, "Unknown partner")
    data = catalogue.payload(slug)
    if data is None:
        raise HTTPException(404, "No shop catalogue for this partner")
    return JSONResponse(data, headers={"Cache-Control": "public, max-age=900"})


@shop_api_router.get("/partners/{slug}/shop/products/{product_id}")
def shop_product(slug: str, product_id: int):
    p = catalogue.get_product(slug, product_id)
    if p is None:
        raise HTTPException(404, "Unknown product")
    return p


def _shop_file(slug: str) -> Path:
    """partner-shop-<slug>.html when the partner has its own look, else the
    Vision Plus page the shop started with."""
    own = FRONTEND_DIR / f"partner-shop-{slug}.html"
    return own if own.is_file() else SHOP_PAGE


def _serve_shop(slug: str = "vision-plus"):
    return FileResponse(
        _shop_file(slug), media_type="text/html",
        headers={"Cache-Control": "no-cache", "X-Robots-Tag": "noindex, nofollow"},
    )


def register_shop_pages(app) -> None:
    """GET {shop_path} (and a trailing-slash redirect) for every partner whose
    flow has a shop. Called from app.main after the routers are mounted."""
    from greenbay_ai_evaluator.partners.config import all_partners

    for cfg in all_partners():
        shop_path = str((cfg.flow or {}).get("shop_path") or "").rstrip("/")
        if not shop_path or shop_path == "/vision-plus/shop":  # Vision Plus keeps its routes below
            continue

        def _make(slug: str, path: str):
            def _serve():
                return _serve_shop(slug)

            def _slash(request: Request):
                q = request.url.query
                return RedirectResponse(url=path + (f"?{q}" if q else ""), status_code=301)

            return _serve, _slash

        serve, slash = _make(cfg.slug, shop_path)
        app.add_api_route(shop_path, serve, methods=["GET"], include_in_schema=False)
        app.add_api_route(shop_path + "/", slash, methods=["GET"], include_in_schema=False)


@shop_page_router.get("/vision-plus/shop", include_in_schema=False)
def vision_plus_shop():
    return _serve_shop("vision-plus")


@shop_page_router.get("/vision-plus/shop/", include_in_schema=False)
def vision_plus_shop_slash(request: Request):
    q = request.url.query
    return RedirectResponse(url="/vision-plus/shop" + (f"?{q}" if q else ""), status_code=301)
