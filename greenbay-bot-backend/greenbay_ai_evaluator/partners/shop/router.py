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


def _serve_shop():
    return FileResponse(
        SHOP_PAGE, media_type="text/html",
        headers={"Cache-Control": "no-cache", "X-Robots-Tag": "noindex, nofollow"},
    )


@shop_page_router.get("/vision-plus/shop", include_in_schema=False)
def vision_plus_shop():
    return _serve_shop()


@shop_page_router.get("/vision-plus/shop/", include_in_schema=False)
def vision_plus_shop_slash(request: Request):
    q = request.url.query
    return RedirectResponse(url="/vision-plus/shop" + (f"?{q}" if q else ""), status_code=301)
