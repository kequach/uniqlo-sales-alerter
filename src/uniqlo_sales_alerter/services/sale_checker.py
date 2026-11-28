"""Core service that orchestrates sale checks.

Delegates to focused modules:

- :mod:`~.filters` — product filtering pipeline
- :mod:`~.stock` — real-time stock verification
- :mod:`~.state` — seen-variant persistence and change classification
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from uniqlo_sales_alerter.clients.uniqlo import UniqloClient
from uniqlo_sales_alerter.models.products import (
    ChangeReason,
    SaleCheckResult,
    SaleItem,
    UniqloProduct,
)
from uniqlo_sales_alerter.services.filters import apply_filters
from uniqlo_sales_alerter.services.state import SeenVariantStore, StateSnapshot
from uniqlo_sales_alerter.services.stock import StockVerifier

if TYPE_CHECKING:
    from uniqlo_sales_alerter.config import AppConfig, WatchedVariant

logger = logging.getLogger(__name__)

STATE_FILE_ENV = "STATE_FILE"
_DEFAULT_STATE_NAME = ".seen_variants.json"

_REASON_CONFIG_MAP: dict[str, ChangeReason] = {
    "new": ChangeReason.NEW,
    "new_variant": ChangeReason.NEW_VARIANT,
    "restocked": ChangeReason.RESTOCKED,
    "price_drop": ChangeReason.PRICE_DROP,
    "price_rise": ChangeReason.PRICE_RISE,
}


def default_state_path() -> Path:
    """Location of the seen-variant state file: ``$STATE_FILE`` or ``./.seen_variants.json``."""
    return Path(os.environ.get(STATE_FILE_ENV) or Path.cwd() / _DEFAULT_STATE_NAME)


def _has_notify_reason(item: SaleItem, notify_reasons: frozenset[ChangeReason]) -> bool:
    """True when any variant of *item* carries a notification-worthy reason."""
    return any(
        reason in notify_reasons
        for reasons in item.variant_changes
        for reason in reasons
    )


def _index_watched(
    variants: list[WatchedVariant],
) -> dict[str, list[WatchedVariant]]:
    """Group watched variants by upper-cased product ID, skipping ID-less entries.

    An empty ID would prefix-match *every* product, so such entries (e.g. a
    watched URL that isn't a product page) are ignored with a warning.
    """
    by_product: dict[str, list[WatchedVariant]] = {}
    for wv in variants:
        if not wv.id:
            logger.warning("Ignoring watched variant without a product ID: %r", wv.url)
            continue
        by_product.setdefault(wv.id.upper(), []).append(wv)
    return by_product


class SaleChecker:
    """Runs sale checks: fetch, filter, verify stock, classify changes, persist.

    *catch_up* controls the ``all_then_new`` catch-up batch (every matching
    deal sent once, on the first check).  The runtime passes ``False`` when
    it rebuilds the checker after a config reload, so the batch is sent
    once per process rather than after every settings change.
    """

    def __init__(
        self,
        config: AppConfig,
        *,
        state_file: Path | None = None,
        catch_up: bool = True,
    ) -> None:
        self._config = config
        self._client = UniqloClient(config)
        self.last_result: SaleCheckResult | None = None

        filters = config.filters
        self._watched_by_product = _index_watched(filters.watched_variants)
        self._watched_ids = set(self._watched_by_product)
        self._ignored_ids = {entry.id.upper() for entry in filters.ignored_products if entry.id}
        if len(self._ignored_ids) < len(filters.ignored_products):
            logger.warning("Ignoring ignored-product entries without a product ID")
        self._ignored_keywords = [
            keyword.lower() for keyword in filters.ignored_keywords if keyword.strip()
        ]

        notifications = config.notifications
        self._notify_reasons = frozenset(
            _REASON_CONFIG_MAP[name] for name in notifications.alert_reasons
        )
        self._state = SeenVariantStore(
            state_file or default_state_path(),
            suppress_low_stock=notifications.suppress_low_stock_alerts,
            low_stock_threshold=notifications.low_stock_threshold,
            retention_days=notifications.state_retention_days,
        )
        # Set when the state file could not be written; used instead of the
        # (stale) file so change detection stays correct until it is fixed.
        self._unsaved_snapshot: StateSnapshot | None = None
        # Change classification always diffs against the persisted state, so
        # NEW / PRICE_DROP / RESTOCKED tags stay honest across restarts.
        # ``notify_on`` only decides what gets dispatched: for
        # ``all_then_new`` the first check sends every matching deal as a
        # catch-up batch.
        self.catch_up_pending = catch_up and notifications.notify_on == "all_then_new"

        self._stock_verifier = StockVerifier(self._client, config, self._watched_by_product)

    @property
    def http_client(self) -> UniqloClient:
        """The underlying Uniqlo API client."""
        return self._client

    async def close(self) -> None:
        """Release underlying HTTP resources."""
        await self._client.aclose()

    # ------------------------------------------------------------------
    # Main check pipeline
    # ------------------------------------------------------------------

    async def check(self) -> SaleCheckResult:
        """Run a full sale check: fetch, filter, verify stock, detect changes."""
        sale_products = await self._client.fetch_sale_products()
        sale_pids = {product.product_id.upper() for product in sale_products}
        all_products = await self._include_watched_products(sale_products, sale_pids)
        matching = await self._verify_stock(self._apply_filters(all_products, sale_pids))

        previous = self._load_state()
        classified = self._state.classify_items(matching, previous)
        for item, (changes, previous_discount) in zip(matching, classified):
            item.variant_changes = changes
            item.previous_discount = previous_discount

        result = SaleCheckResult(
            total_products_scanned=len(all_products),
            total_on_sale=len(sale_products),
            matching_deals=matching,
            new_deals=self._deals_to_report(matching),
        )
        self._save_state(self._state.advance(previous, matching))
        self.last_result = result
        return result

    def _deals_to_report(self, matching: list[SaleItem]) -> list[SaleItem]:
        """Deals carrying an enabled change reason — or, on a catch-up, all of them.

        The ``all_then_new`` catch-up still honours
        ``suppress_low_stock_alerts``: a deal whose only variants are
        suppressed low-stock has no persistable keys and stays silent,
        exactly as it would in steady state.
        """
        if self.catch_up_pending:
            self.catch_up_pending = False
            return [item for item in matching if self._state.current_variant_keys(item)]
        return [item for item in matching if _has_notify_reason(item, self._notify_reasons)]

    def _load_state(self) -> StateSnapshot:
        if self._unsaved_snapshot is not None:
            return self._unsaved_snapshot
        try:
            return self._state.load()
        except OSError as exc:
            logger.error("Cannot read state file %s: %s", self._state.path, exc)
            return StateSnapshot()

    def _save_state(self, snapshot: StateSnapshot) -> None:
        try:
            self._state.save(snapshot)
        except OSError as exc:
            logger.error(
                "Cannot write state file %s: %s — keeping state in memory, so "
                "deals may be re-sent as new after a restart",
                self._state.path, exc,
            )
            self._unsaved_snapshot = snapshot
        else:
            self._unsaved_snapshot = None

    # ------------------------------------------------------------------
    # Pipeline steps (patched in tests to isolate the stages)
    # ------------------------------------------------------------------

    def _apply_filters(
        self,
        products: list[UniqloProduct],
        sale_product_ids: set[str] | None = None,
    ) -> list[SaleItem]:
        """Delegate to :func:`filters.apply_filters`."""
        return apply_filters(
            products,
            config=self._config,
            watched_ids=self._watched_ids,
            watched_by_product=self._watched_by_product,
            ignored_ids=self._ignored_ids,
            ignored_keywords=self._ignored_keywords,
            sale_product_ids=sale_product_ids,
        )

    async def _verify_stock(self, items: list[SaleItem]) -> list[SaleItem]:
        """Delegate to :meth:`StockVerifier.verify`."""
        return await self._stock_verifier.verify(items)

    async def _include_watched_products(
        self, sale_products: list[UniqloProduct], sale_pids: set[str],
    ) -> list[UniqloProduct]:
        """Append watched products that are missing from the sale feed."""
        missing_ids = sorted({
            wv.id
            for pid in self._watched_ids - sale_pids
            for wv in self._watched_by_product[pid]
        })
        if not missing_ids:
            return list(sale_products)
        watched_extra = await self._client.fetch_products_by_ids(missing_ids)
        logger.debug(
            "Fetched %d watched product(s) not currently on sale", len(watched_extra),
        )
        return [*sale_products, *watched_extra]
