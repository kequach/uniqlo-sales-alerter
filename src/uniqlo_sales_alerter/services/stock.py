"""Real-time stock verification for sale items.

Fetches each item's L2 variants (colour × size) and per-variant stock,
keeps only the sizes that are actually purchasable, and picks the colour
each size links to.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from uniqlo_sales_alerter.models.products import (
    AVAILABLE_STOCK_STATUSES,
    SaleItem,
    StockVariant,
    build_product_url,
    is_low_stock,
)

if TYPE_CHECKING:
    from uniqlo_sales_alerter.clients.uniqlo import UniqloClient
    from uniqlo_sales_alerter.config import AppConfig, WatchedVariant

logger = logging.getLogger(__name__)

_MAX_STOCK_CONCURRENCY = 10

#: ``{PRODUCT_ID: {size code: colour code}}`` — the colour linked for each size.
LinkedColors = Mapping[str, Mapping[str, str]]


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
        self._low_stock_threshold = config.notifications.low_stock_threshold

    async def verify(
        self, items: list[SaleItem], *, linked_colors: LinkedColors | None = None,
    ) -> list[SaleItem]:
        """Fetch real-time stock and keep only in-stock sizes.

        Items without any in-stock size are dropped.  When an item's stock
        data cannot be fetched it is kept with its listing data, so a
        transient API error never silently hides a deal.  *linked_colors*
        are the colours the previous check linked (see
        :func:`pick_in_stock_variant`).
        """
        if not items:
            return items

        linked_colors = linked_colors or {}
        concurrency = asyncio.Semaphore(_MAX_STOCK_CONCURRENCY)

        async def _limited(item: SaleItem) -> SaleItem | None:
            async with concurrency:
                return await self._verify_one(
                    item, linked_colors.get(item.product_id.upper(), {}),
                )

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

    async def _verify_one(
        self, item: SaleItem, linked: Mapping[str, str],
    ) -> SaleItem | None:
        """Verify stock for a single item; returns *None* to drop it.

        *linked* maps size codes to the colour the previous check linked.
        """
        l2s, stock_map = await asyncio.gather(
            self._client.fetch_product_l2s(item.product_id, item.price_group),
            self._client.fetch_variant_stock(item.product_id, item.price_group),
        )
        if not l2s or not stock_map:
            return item

        watched_colors, linked_colors = self._color_preferences(item, l2s, linked)
        picked = [
            (size_name, variant)
            for size_name in item.available_sizes
            if (variant := pick_in_stock_variant(
                size_name, l2s, stock_map,
                watched_colors=watched_colors.get(size_name.upper(), ()),
                linked_color=linked_colors.get(size_name.upper()),
                low_stock_threshold=self._low_stock_threshold,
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

    def _color_preferences(
        self, item: SaleItem, l2s: list[dict[str, Any]], linked: Mapping[str, str],
    ) -> tuple[dict[str, list[str]], dict[str, str]]:
        """Watched colours and previously linked colours, keyed by upper-cased size name."""
        watched = self._watched_by_product.get(item.product_id.upper(), [])
        if not watched and not linked:
            return {}, {}
        size_names = {
            l2.get("size", {}).get("displayCode", ""): l2.get("size", {}).get("name", "").upper()
            for l2 in l2s
        }
        watched_colors: dict[str, list[str]] = {}
        for wv in watched:
            size_name = size_names.get(wv.size, "")
            if size_name and wv.color:
                watched_colors.setdefault(size_name, []).append(wv.color)
        linked_colors = {
            size_names[size_code]: color
            for size_code, color in linked.items()
            if size_names.get(size_code)
        }
        return watched_colors, linked_colors


def pick_in_stock_variant(
    size_name: str,
    l2s: list[dict[str, Any]],
    stock_map: dict[str, dict[str, Any]],
    *,
    watched_colors: Sequence[str] = (),
    linked_color: str | None = None,
    low_stock_threshold: int = 0,
) -> StockVariant | None:
    """Pick the in-stock colour variant to link for *size_name*.

    In order of preference:

    1. the first of *watched_colors* that is in stock, whatever its quantity;
    2. *linked_color*, the colour the previous check linked, while it is in
       stock and not running low (unless the best-stocked colour is low too),
       so a size doesn't switch colours, and get tagged NEW VARIANT or
       RESTOCKED, whenever another colour has a few more units;
    3. the colour with the most units.

    Returns *None* when no colour of that size is in stock.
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
    by_color = {candidate.color_display_code: candidate for candidate in candidates}
    for color in watched_colors:
        if color in by_color:
            return by_color[color]

    best = max(candidates, key=lambda variant: variant.quantity)
    kept = by_color.get(linked_color or "")
    if kept is not None and (
        not _runs_low(kept, low_stock_threshold) or _runs_low(best, low_stock_threshold)
    ):
        return kept
    return best


def _runs_low(variant: StockVariant, threshold: int) -> bool:
    return is_low_stock(variant.quantity, variant.status, threshold)
