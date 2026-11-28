"""Metadata enrichment for watched variants and ignored products.

Resolves product names and human-readable colour/size names, and fills in
missing URLs, using the Uniqlo API.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from uniqlo_sales_alerter.models.products import (
    DEFAULT_PRICE_GROUP,
    UniqloProduct,
    build_product_url,
)

if TYPE_CHECKING:
    from uniqlo_sales_alerter.clients.uniqlo import UniqloClient
    from uniqlo_sales_alerter.config import AppConfig, IgnoredProduct, WatchedVariant

logger = logging.getLogger(__name__)


def _find_color_name(l2s: list[dict[str, Any]], color_code: str) -> str:
    """Look up the human-readable colour name from L2 variant data."""
    for l2 in l2s:
        color = l2.get("color", {})
        if color.get("displayCode") == color_code:
            return color.get("name", "")
    return ""


def _find_size_name(product: UniqloProduct, size_code: str) -> str:
    """Look up the human-readable size name from a product's size list."""
    for size_entry in product.sizes:
        if size_entry.display_code == size_code:
            return size_entry.name
    return ""


def _variant_is_incomplete(wv: WatchedVariant) -> bool:
    return bool(wv.id) and not (wv.name and wv.color_name and wv.size_name and wv.url)


def _ignored_is_incomplete(entry: IgnoredProduct) -> bool:
    return bool(entry.id) and not (entry.name and entry.url)


async def enrich_config(config: AppConfig, client: UniqloClient) -> bool:
    """Fill in missing metadata for watched variants and ignored products.

    The product lookup and all L2 (colour name) lookups run concurrently.
    Returns ``True`` when at least one entry was updated (the caller should
    persist the config).
    """
    variants = [wv for wv in config.filters.watched_variants if _variant_is_incomplete(wv)]
    ignored = [
        entry for entry in config.filters.ignored_products if _ignored_is_incomplete(entry)
    ]
    if not variants and not ignored:
        return False

    product_ids = sorted({wv.id for wv in variants} | {entry.id for entry in ignored})
    l2_requests = sorted({
        (wv.id, wv.price_group) for wv in variants if not (wv.color_name and wv.size_name)
    })
    products, *l2_results = await asyncio.gather(
        client.fetch_products_by_ids(product_ids),
        *(client.fetch_product_l2s(pid, pg) for pid, pg in l2_requests),
    )
    product_by_id = {product.product_id.upper(): product for product in products}
    l2s_by_product = {pid.upper(): l2s for (pid, _), l2s in zip(l2_requests, l2_results)}

    base = config.product_page_base
    changed = False
    for entry in ignored:
        changed |= _enrich_ignored(entry, product_by_id.get(entry.id.upper()), base)
    for wv in variants:
        pid = wv.id.upper()
        changed |= _enrich_variant(
            wv, product_by_id.get(pid), l2s_by_product.get(pid, []), base,
        )

    if changed:
        logger.debug(
            "Enriched metadata for %d watched variant(s) and %d ignored product(s)",
            len(variants), len(ignored),
        )
    return changed


def _enrich_ignored(
    entry: IgnoredProduct, product: UniqloProduct | None, base: str,
) -> bool:
    """Fill the name and URL of an ignored product; True when anything changed."""
    before = (entry.name, entry.url)
    if product and not entry.name:
        entry.name = product.name
    if not entry.url:
        price_group = (product.price_group if product else "") or DEFAULT_PRICE_GROUP
        entry.url = build_product_url(base, entry.id, price_group)
    return (entry.name, entry.url) != before


def _enrich_variant(
    wv: WatchedVariant,
    product: UniqloProduct | None,
    l2s: list[dict[str, Any]],
    base: str,
) -> bool:
    """Fill the name, URL, size and colour names of a watched variant."""
    before = (wv.name, wv.url, wv.size_name, wv.color_name)
    if product and not wv.name:
        wv.name = product.name
    if not wv.url:
        wv.url = build_product_url(base, wv.id, wv.price_group, wv.color, wv.size)
    if product and not wv.size_name:
        wv.size_name = _find_size_name(product, wv.size)
    if not wv.color_name:
        wv.color_name = _find_color_name(l2s, wv.color)
    return (wv.name, wv.url, wv.size_name, wv.color_name) != before
