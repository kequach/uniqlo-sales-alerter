"""Real-time stock verification for sale items.

Fetches each item's L2 variants (colour × size) and per-variant stock,
keeps only the sizes that are actually purchasable, and picks the colour
each size links to.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from uniqlo_sales_alerter.models.products import (
    AVAILABLE_STOCK_STATUSES,
    SaleItem,
    StockVariant,
    build_product_url,
)

if TYPE_CHECKING:
    from uniqlo_sales_alerter.clients.uniqlo import UniqloClient
    from uniqlo_sales_alerter.config import AppConfig, WatchedVariant

logger = logging.getLogger(__name__)

_MAX_STOCK_CONCURRENCY = 10


class StockVerifier:
    """Verifies real-time stock for a batch of :class:`SaleItem` objects."""

    def __init__(
        self,
        client: UniqloClient,
        config: AppConfig,
        watched_by_product: dict[str, list[WatchedVariant]],
    ) -> None:
        self._client = client
        self._config = config
        self._watched_by_product = watched_by_product

    async def verify(self, items: list[SaleItem]) -> list[SaleItem]:
        """Fetch real-time stock and keep only in-stock sizes.

        Items without any in-stock size are dropped.  When an item's stock
        data cannot be fetched it is kept with its listing data, so a
        transient API error never silently hides a deal.
        """
        if not items:
            return items

        concurrency = asyncio.Semaphore(_MAX_STOCK_CONCURRENCY)

        async def _limited(item: SaleItem) -> SaleItem | None:
            async with concurrency:
                return await self._verify_one(item)

        results = await asyncio.gather(
            *(_limited(item) for item in items), return_exceptions=True,
        )

        verified: list[SaleItem] = []
        for item, result in zip(items, results):
            # BaseException: a stray CancelledError from a lookup is a result here too
            if isinstance(result, BaseException):
                logger.warning(
                    "Stock check failed for %s, keeping listing data: %r",
                    item.product_id, result,
                )
                verified.append(item)
            elif result is not None:
                verified.append(result)
            else:
                logger.debug("Dropped %s — no in-stock sizes", item.product_id)
        return verified

    async def _verify_one(self, item: SaleItem) -> SaleItem | None:
        """Verify stock for a single item; returns *None* to drop it."""
        l2s, stock_map = await asyncio.gather(
            self._client.fetch_product_l2s(item.product_id, item.price_group),
            self._client.fetch_variant_stock(item.product_id, item.price_group),
        )
        if not l2s or not stock_map:
            return item

        preferred_colors = self._preferred_color_map(item, l2s)
        picked = [
            (size_name, variant)
            for size_name in item.available_sizes
            if (variant := pick_in_stock_variant(
                size_name, l2s, stock_map,
                preferred_color=preferred_colors.get(size_name.upper()),
            )) is not None
        ]
        if not picked:
            return None

        base = self._config.product_page_base
        return item.model_copy(update={
            "available_sizes": [size_name for size_name, _ in picked],
            "product_urls": [
                build_product_url(
                    base, item.product_id, item.price_group,
                    variant.color_display_code, variant.size_display_code,
                )
                for _, variant in picked
            ],
            "color_names": [variant.color_name for _, variant in picked],
            "stock_quantities": [variant.quantity for _, variant in picked],
            "stock_statuses": [variant.status for _, variant in picked],
        })

    def _preferred_color_map(
        self, item: SaleItem, l2s: list[dict[str, Any]],
    ) -> dict[str, str]:
        """Map upper-cased size names to the colour a watched variant asks for."""
        watched = self._watched_by_product.get(item.product_id.upper(), [])
        if not watched:
            return {}
        size_names = {
            l2.get("size", {}).get("displayCode", ""): l2.get("size", {}).get("name", "")
            for l2 in l2s
        }
        preferred: dict[str, str] = {}
        for wv in watched:
            size_name = size_names.get(wv.size, "").upper()
            if size_name and wv.color:
                preferred[size_name] = wv.color
        return preferred


def pick_in_stock_variant(
    size_name: str,
    l2s: list[dict[str, Any]],
    stock_map: dict[str, dict[str, Any]],
    preferred_color: str | None = None,
) -> StockVariant | None:
    """Pick the in-stock colour variant to link for *size_name*.

    A *preferred_color* (from a watched variant) wins whenever it is in
    stock, regardless of quantity; otherwise the highest-quantity colour
    is chosen.  Returns *None* when no colour of that size is in stock.
    """
    wanted = size_name.upper()
    candidates: list[StockVariant] = []
    for l2 in l2s:
        size_data = l2.get("size", {})
        if size_data.get("name", "").upper() != wanted:
            continue
        stock = stock_map.get(l2.get("l2Id", ""), {})
        status = stock.get("statusCode", "")
        if status not in AVAILABLE_STOCK_STATUSES:
            continue
        color_data = l2.get("color", {})
        candidates.append(StockVariant(
            color_display_code=color_data.get("displayCode", ""),
            size_display_code=size_data.get("displayCode", ""),
            color_name=color_data.get("name", ""),
            quantity=stock.get("quantity", 0),
            status=status,
        ))

    if not candidates:
        return None
    if preferred_color:
        for candidate in candidates:
            if candidate.color_display_code == preferred_color:
                return candidate
    return max(candidates, key=lambda variant: variant.quantity)
