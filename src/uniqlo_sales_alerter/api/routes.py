"""FastAPI REST endpoints and browser-friendly action links."""

from __future__ import annotations

import copy
import html
import logging
from string import Template
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import ValidationError

from uniqlo_sales_alerter.config import (
    AppConfig,
    IgnoredProduct,
    WatchedVariant,
    parse_uniqlo_url,
)
from uniqlo_sales_alerter.models.products import SaleCheckResult, SaleItem
from uniqlo_sales_alerter.runtime import ConfigMutation, Runtime
from uniqlo_sales_alerter.services.state import StateFileError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1")
actions_router = APIRouter(prefix="/actions")

REDACTED = "***"
_SECRET_PATHS: tuple[tuple[str, ...], ...] = (
    ("notifications", "channels", "telegram", "bot_token"),
    ("notifications", "channels", "email", "smtp_password"),
)


def get_runtime(request: Request) -> Runtime:
    """FastAPI dependency — the :class:`Runtime` created during lifespan."""
    return request.app.state.runtime


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------


def _walk(data: dict[str, Any], path: tuple[str, ...]) -> tuple[dict[str, Any], str]:
    """Return ``(parent_dict, leaf_key)`` for *path* in *data*."""
    node = data
    for segment in path[:-1]:
        node = node.get(segment, {})
    return node, path[-1]


def redact_secrets(data: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a config dump with secrets replaced by ``"***"``."""
    redacted = copy.deepcopy(data)
    for path in _SECRET_PATHS:
        node, key = _walk(redacted, path)
        if node.get(key):
            node[key] = REDACTED
    return redacted


def _restore_secrets(body: dict[str, Any], current: AppConfig) -> None:
    """Replace ``"***"`` placeholders in *body* with the real values from *current*."""
    current_data = current.model_dump()
    for path in _SECRET_PATHS:
        node, key = _walk(body, path)
        if node.get(key) == REDACTED:
            source, source_key = _walk(current_data, path)
            node[key] = source.get(source_key, "")


# ---------------------------------------------------------------------------
# REST API
# ---------------------------------------------------------------------------


def _latest_result(runtime: Runtime) -> SaleCheckResult:
    """The latest sale-check result, or HTTP 503 before the first check."""
    result = runtime.last_result
    if result is None:
        raise HTTPException(status_code=503, detail="No sale check has been run yet")
    return result


@router.get("/sales", response_model=SaleCheckResult)
async def get_sales(
    runtime: Runtime = Depends(get_runtime),
    gender: str | None = Query(
        None, description="Filter by gender (men/women/unisex)",
    ),
    min_discount: float | None = Query(
        None, ge=0, le=100, description="Override minimum discount %",
    ),
) -> SaleCheckResult:
    """Return the latest cached sale-check results, optionally filtered."""
    result = _latest_result(runtime)
    deals = result.matching_deals

    if gender is not None:
        wanted = {gender.upper(), "UNISEX"}
        deals = [deal for deal in deals if deal.gender.upper() in wanted]
    if min_discount is not None:
        deals = [deal for deal in deals if deal.discount_percentage >= min_discount]

    deal_ids = {deal.product_id for deal in deals}
    return result.model_copy(update={
        "matching_deals": deals,
        "new_deals": [deal for deal in result.new_deals if deal.product_id in deal_ids],
    })


@router.post("/sales/check", response_model=SaleCheckResult)
async def trigger_check(runtime: Runtime = Depends(get_runtime)) -> SaleCheckResult:
    """Run a sale check now (dispatching notifications) and return its result."""
    try:
        return await runtime.run_check()
    except StateFileError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/products/{product_id}", response_model=SaleItem)
async def get_product(product_id: str, runtime: Runtime = Depends(get_runtime)) -> SaleItem:
    """Look up a specific product in the latest results."""
    result = _latest_result(runtime)
    for deal in result.matching_deals:
        if deal.product_id == product_id:
            return deal
    raise HTTPException(
        status_code=404, detail=f"Product {product_id} not found in current deals",
    )


async def _resolve_name(product_id: str, runtime: Runtime) -> str | None:
    """Look up a product's name in the Uniqlo catalogue (``None`` when unknown)."""
    client = runtime.state.sale_checker.http_client
    products = await client.fetch_products_by_ids([product_id])
    return products[0].name if products else None


@router.get("/products/{product_id}/verify")
async def verify_product(
    product_id: str, runtime: Runtime = Depends(get_runtime),
) -> dict[str, str]:
    """Check that a product exists in the Uniqlo catalogue and return its name."""
    name = await _resolve_name(product_id, runtime)
    if name is None:
        raise HTTPException(
            status_code=404,
            detail=f"Product {product_id} not found in the Uniqlo catalogue",
        )
    return {"product_id": product_id, "name": name}


@router.get("/config")
async def get_config(runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    """Return the active configuration (secrets are redacted)."""
    return redact_secrets(runtime.config.model_dump())


@router.put("/config")
async def update_config(
    runtime: Runtime = Depends(get_runtime),
    body: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    """Validate, persist, and activate a complete configuration.

    Redacted secrets (``"***"``) in *body* keep their current values.
    Errors are returned as JSON because the settings page displays them.
    """

    def replace(current: AppConfig) -> AppConfig:
        _restore_secrets(body, current)
        return AppConfig.model_validate(body)

    try:
        await runtime.update_config(replace)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail=f"Could not save the configuration: {exc}",
        ) from exc
    except Exception as exc:  # the settings page shows JSON errors, never a bare 500
        logger.exception("Config saved but reload failed")
        raise HTTPException(
            status_code=500, detail=f"Config saved but reload failed: {exc}",
        ) from exc

    return {
        "status": "ok",
        "message": "Configuration saved and reloaded",
        "config": redact_secrets(runtime.config.model_dump()),
    }


# ---------------------------------------------------------------------------
# Browser action endpoints (GET so they work as plain links in notifications)
# ---------------------------------------------------------------------------

_ACTION_PAGE = Template("""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>$title</title>
<style>
body{font-family:"Helvetica Neue",Helvetica,Arial,sans-serif;
background:#f2f2f2;display:flex;align-items:center;justify-content:center;
min-height:100vh;margin:0;color:#333}
.card{background:#fff;border-radius:6px;padding:40px 48px;text-align:center;
box-shadow:0 2px 12px rgba(0,0,0,.08);max-width:460px}
h1{color:#ED1D24;font-size:1.3rem;margin-bottom:12px}
p{color:#555;font-size:.95rem;line-height:1.5}
</style></head><body><div class="card">
<h1>$title</h1><p>$body</p>
<p style="margin-top:18px;font-size:.8rem;color:#999">
You can close this tab.</p>
</div></body></html>""")


def _action_page(title: str, body: str) -> HTMLResponse:
    """Render the confirmation page for an action link (*body* is pre-escaped HTML)."""
    return HTMLResponse(_ACTION_PAGE.substitute(title=html.escape(title), body=body))


def _bold(text: str) -> str:
    return f"<b>{html.escape(text)}</b>"


def _not_found_page(product_id: str) -> HTMLResponse:
    return _action_page(
        "Product not found",
        f"Could not find {_bold(product_id)} in the Uniqlo catalogue. "
        "Check the product ID or URL and try again.",
    )


async def _save_action(runtime: Runtime, mutate: ConfigMutation) -> HTMLResponse | None:
    """Apply an action's config change; return an error page when it can't be saved."""
    try:
        await runtime.update_config(mutate)
    except OSError as exc:
        logger.error("Could not save the configuration: %s", exc)
        return _action_page(
            "Could not save",
            f"The configuration file could not be written: {html.escape(str(exc))}",
        )
    return None


@actions_router.get("/ignore/{product_id}")
async def action_ignore(
    product_id: str,
    runtime: Runtime = Depends(get_runtime),
    name: str = Query(""),
) -> HTMLResponse:
    """Add a product to the ignore list."""
    pid_upper = product_id.upper()

    def is_ignored(config: AppConfig) -> bool:
        return any(entry.id.upper() == pid_upper for entry in config.filters.ignored_products)

    if is_ignored(runtime.config):
        return _action_page(
            "Already ignored", f"{_bold(name or product_id)} is already on your ignore list.",
        )
    name = name or await _resolve_name(product_id, runtime) or ""
    if not name:
        return _not_found_page(product_id)

    def add(current: AppConfig) -> AppConfig | None:
        if is_ignored(current):
            return None
        updated = current.model_copy(deep=True)
        updated.filters.ignored_products.append(IgnoredProduct(id=product_id, name=name))
        return updated

    if error_page := await _save_action(runtime, add):
        return error_page
    return _action_page("Product ignored", f"{_bold(name)} has been added to your ignore list.")


@actions_router.get("/unwatch/{product_id}")
async def action_unwatch(
    product_id: str,
    runtime: Runtime = Depends(get_runtime),
    name: str = Query(""),
    color: str = Query(""),
    size: str = Query(""),
) -> HTMLResponse:
    """Remove a watched variant.

    With *color* and *size* only that variant is removed; without them every
    watched variant of the product is (the link format used before 1.6).
    """
    pid_upper = product_id.upper()

    def matches(wv: WatchedVariant) -> bool:
        if color or size:
            return wv.key == (pid_upper, color, size)
        return wv.id.upper() == pid_upper

    if not any(matches(wv) for wv in runtime.config.filters.watched_variants):
        return _action_page(
            "Not watched", f"{_bold(name or product_id)} is not on your watch list.",
        )

    def remove(current: AppConfig) -> AppConfig | None:
        updated = current.model_copy(deep=True)
        variants = updated.filters.watched_variants
        kept = [wv for wv in variants if not matches(wv)]
        if len(kept) == len(variants):
            return None
        updated.filters.watched_variants = kept
        return updated

    if error_page := await _save_action(runtime, remove):
        return error_page
    return _action_page(
        "Variant unwatched", f"{_bold(name or product_id)} has been removed from your watch list.",
    )


@actions_router.get("/watch/{product_id}")
async def action_watch(
    product_id: str,
    runtime: Runtime = Depends(get_runtime),
    name: str = Query(""),
    url: str = Query(""),
) -> HTMLResponse:
    """Add a variant — the colour and size encoded in *url* — to the watch list."""
    fields = parse_uniqlo_url(url)
    color, size = fields["color"], fields["size"]
    variant_key = (product_id.upper(), color, size)

    def is_watched(config: AppConfig) -> bool:
        return any(wv.key == variant_key for wv in config.filters.watched_variants)

    if is_watched(runtime.config):
        return _action_page(
            "Already watched", f"{_bold(name or product_id)} is already on your watch list.",
        )
    name = name or await _resolve_name(product_id, runtime) or ""
    if not name:
        return _not_found_page(product_id)

    def add(current: AppConfig) -> AppConfig | None:
        if is_watched(current):
            return None
        updated = current.model_copy(deep=True)
        updated.filters.watched_variants.append(WatchedVariant(
            url=url, id=product_id, price_group=fields["price_group"],
            name=name, color=color, size=size,
        ))
        return updated

    if error_page := await _save_action(runtime, add):
        return error_page
    return _action_page("Variant watched", f"{_bold(name)} has been added to your watch list.")
