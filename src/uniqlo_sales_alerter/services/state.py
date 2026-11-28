"""Seen-variant state for new-deal and change detection.

Tracks which product variants have been seen — and at which discount and
stock level — so notifications only fire for genuine changes.  State is
persisted to a JSON file holding three structures:

- ``variants``: set of ``product_id:color:size:discount`` keys ("have we
  seen this variant at this price?").  Unknown-discount deals use the
  literal ``sale`` instead of a percentage; deals without variant URLs
  fall back to ``product_id:discount``.
- ``stock_buckets``: per-variant ``"in" | "low" | "oos"`` keyed by
  ``product_id:color:size``.  Used to detect RESTOCKED transitions.
- ``last_seen``: ISO-8601 UTC timestamp per ``product_id:color:size``,
  used to TTL-prune variants that sold out or stopped matching.

Files holding only ``{"variants": [...]}`` (pre-1.6) still load: the
missing sidecars default to empty, so the first run raises no false tags.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from uniqlo_sales_alerter.models.products import (
    STOCK_IN,
    STOCK_LOW,
    STOCK_OOS,
    ChangeReason,
    SaleItem,
    is_low_stock,
    parse_variant_codes,
    stock_bucket,
)

logger = logging.getLogger(__name__)

_UNKNOWN_DISCOUNT_SUFFIX = "sale"

#: ``(previous bucket, current bucket)`` pairs reported as RESTOCKED.
_RESTOCK_TRANSITIONS = frozenset({
    (STOCK_OOS, STOCK_IN),
    (STOCK_OOS, STOCK_LOW),
    (STOCK_LOW, STOCK_IN),
})

#: Per-variant change reasons plus the highest previously seen discount.
VariantChanges = tuple[list[list[ChangeReason]], float | None]


@dataclass(frozen=True, slots=True)
class StateSnapshot:
    """Persisted state: seen variant keys plus per-variant sidecars."""

    variants: set[str] = field(default_factory=set)
    stock_buckets: dict[str, str] = field(default_factory=dict)
    last_seen: dict[str, str] = field(default_factory=dict)


class StateFileError(Exception):
    """The state file exists but cannot be read."""


class CorruptStateError(StateFileError):
    """The state file can be read but does not hold valid state."""


def _bucket_key(product_id: str, color: str, size: str) -> str:
    """Stable variant key without the discount suffix."""
    return f"{product_id}:{color}:{size}"


def _discount_suffix(discount: float, known: bool) -> str:
    """Format the discount portion of a variant set-key."""
    return f"{discount:g}" if known else _UNKNOWN_DISCOUNT_SUFFIX


def _split_variant_key(variant_key: str) -> tuple[str, str]:
    """Split ``pid:color:size:discount`` into ``("pid:color:size", "discount")``."""
    head, _, suffix = variant_key.rpartition(":")
    return (head, suffix) if head else (variant_key, "")


def _parse_discount(suffix: str) -> float | None:
    """Numeric discount of a key suffix; ``None`` for ``sale`` or garbage."""
    if suffix == _UNKNOWN_DISCOUNT_SUFFIX:
        return None
    try:
        return float(suffix)
    except ValueError:
        return None


def _is_older_than(timestamp: str, cutoff: datetime) -> bool:
    """True when ISO *timestamp* precedes *cutoff* (naive times count as UTC)."""
    try:
        moment = datetime.fromisoformat(timestamp)
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment < cutoff


@dataclass(frozen=True, slots=True)
class _SeenIndex:
    """Previously seen variant keys, indexed for constant-time lookups.

    Classification probes the seen-set for every variant of every deal;
    scanning all keys with ``startswith`` each time made a check
    O(variants × seen keys).
    """

    product_ids: frozenset[str]
    discounts_by_variant: dict[str, list[float]]

    @classmethod
    def build(cls, seen: Iterable[str]) -> _SeenIndex:
        """Index *seen* variant keys in a single pass."""
        product_ids: set[str] = set()
        discounts: defaultdict[str, list[float]] = defaultdict(list)
        for key in seen:
            product_ids.add(key.split(":", 1)[0])
            variant, suffix = _split_variant_key(key)
            seen_discounts = discounts[variant]  # registers the variant even for "sale"
            discount = _parse_discount(suffix)
            if discount is not None:
                seen_discounts.append(discount)
        return cls(frozenset(product_ids), dict(discounts))


class SeenVariantStore:
    """Persists seen-variant state and diffs each check against it.

    A variant-set key has the form ``product_id:color:size:discount`` and
    uniquely identifies a purchasable variant at a specific price point.
    Sidecar dicts use ``product_id:color:size`` (no discount) so that
    price changes don't create disconnected history.
    """

    def __init__(
        self,
        path: Path,
        *,
        suppress_low_stock: bool = False,
        low_stock_threshold: int = 0,
        retention_days: int = 30,
    ) -> None:
        self._path = path
        self._suppress_low_stock = suppress_low_stock
        self._low_stock_threshold = low_stock_threshold
        self._retention_days = retention_days

    @property
    def path(self) -> Path:
        """Location of the JSON state file."""
        return self._path

    # ------------------------------------------------------------------
    # Disk I/O
    # ------------------------------------------------------------------

    def load(self) -> StateSnapshot:
        """Load persisted state; an empty snapshot when there is no state file yet.

        Raises :class:`StateFileError` when the file exists but can't be
        read, and its subclass :class:`CorruptStateError` when it doesn't
        hold valid state.
        """
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            logger.debug("No state file at %s — starting fresh", self._path)
            return StateSnapshot()
        except UnicodeDecodeError as exc:
            raise CorruptStateError(f"Corrupt state file {self._path}: {exc}") from exc
        except OSError as exc:
            raise StateFileError(f"Cannot read state file {self._path}: {exc}") from exc
        try:
            data = json.loads(text)
            return StateSnapshot(
                variants=set(data.get("variants", [])),
                stock_buckets=dict(data.get("stock_buckets", {})),
                last_seen=dict(data.get("last_seen", {})),
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise CorruptStateError(f"Corrupt state file {self._path}: {exc}") from exc

    def save(self, snapshot: StateSnapshot) -> None:
        """Persist *snapshot*, pruning variants not seen within the retention window.

        Only variants that are out of stock (or have no recorded stock) and
        whose ``last_seen`` is older than the retention window are dropped;
        variants that are still observed are never pruned, so long-running
        deals never re-trigger as ``NEW``.
        """
        pruned = self._prune(snapshot)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": datetime.now(UTC).isoformat(),
            "variants": sorted(pruned.variants),
            "stock_buckets": dict(sorted(pruned.stock_buckets.items())),
            "last_seen": dict(sorted(pruned.last_seen.items())),
        }
        self._path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        logger.debug(
            "Saved %d variant keys, %d stock buckets to %s",
            len(pruned.variants), len(pruned.stock_buckets), self._path,
        )

    def _prune(self, snapshot: StateSnapshot) -> StateSnapshot:
        if self._retention_days <= 0:
            return snapshot
        cutoff = datetime.now(UTC) - timedelta(days=self._retention_days)
        expired = {
            key for key, timestamp in snapshot.last_seen.items()
            if snapshot.stock_buckets.get(key, STOCK_OOS) == STOCK_OOS
            and _is_older_than(timestamp, cutoff)
        }
        if not expired:
            return snapshot

        logger.debug(
            "Pruned %d stale variant(s) older than %d days",
            len(expired), self._retention_days,
        )
        return StateSnapshot(
            variants={
                key for key in snapshot.variants
                if _split_variant_key(key)[0] not in expired
            },
            stock_buckets={
                key: bucket for key, bucket in snapshot.stock_buckets.items()
                if key not in expired
            },
            last_seen={
                key: timestamp for key, timestamp in snapshot.last_seen.items()
                if key not in expired
            },
        )

    # ------------------------------------------------------------------
    # Per-item keys
    # ------------------------------------------------------------------

    @staticmethod
    def linked_colors(snapshot: StateSnapshot) -> dict[str, dict[str, str]]:
        """``{PRODUCT_ID: {size code: colour code}}`` of the variants recorded in stock.

        Those are the colours the previous checks linked for each size, which
        stock verification keeps linking while they stay in stock.  When
        several colours of a size are recorded in stock, the most recently
        seen one wins.
        """
        latest: dict[tuple[str, str], tuple[str, str]] = {}
        for key, bucket in snapshot.stock_buckets.items():
            parts = key.split(":")
            if bucket == STOCK_OOS or len(parts) != 3:
                continue
            product_id, color, size = parts
            seen_at = snapshot.last_seen.get(key, "")
            variant = (product_id.upper(), size)
            if variant not in latest or seen_at > latest[variant][0]:
                latest[variant] = (seen_at, color)
        linked: dict[str, dict[str, str]] = defaultdict(dict)
        for (product_id, size), (_, color) in latest.items():
            linked[product_id][size] = color
        return dict(linked)

    def current_variant_keys(self, item: SaleItem) -> set[str]:
        """Extract ``product_id:color:size:discount`` keys from *item*.

        When low-stock suppression is on, low-stock variants are omitted so
        they stay "unseen" — the user is only alerted once stock climbs
        back above the threshold.
        """
        suffix = _discount_suffix(item.discount_percentage, item.has_known_discount)
        keys: set[str] = set()
        has_variant_urls = False
        for idx, color, size in self._variant_codes(item):
            has_variant_urls = True
            if not self._is_suppressed(item, idx):
                keys.add(f"{_bucket_key(item.product_id, color, size)}:{suffix}")
        if not has_variant_urls:
            keys.add(f"{item.product_id}:{suffix}")
        return keys

    @staticmethod
    def _variant_codes(item: SaleItem) -> Iterator[tuple[int, str, str]]:
        """Yield ``(index, color, size)`` for each variant URL carrying both codes."""
        for idx, url in enumerate(item.product_urls):
            color, size = parse_variant_codes(url)
            if color and size:
                yield idx, color, size

    def _is_suppressed(self, item: SaleItem, idx: int) -> bool:
        """True when low-stock suppression hides the variant at *idx*."""
        if not self._suppress_low_stock:
            return False
        variant = item.variant_at(idx)
        return is_low_stock(variant.quantity, variant.status, self._low_stock_threshold)

    def _current_bucket(self, item: SaleItem, idx: int) -> str | None:
        variant = item.variant_at(idx)
        return stock_bucket(variant.quantity, variant.status, self._low_stock_threshold)

    # ------------------------------------------------------------------
    # Change classification
    # ------------------------------------------------------------------

    def classify_items(
        self, items: list[SaleItem], previous: StateSnapshot,
    ) -> list[VariantChanges]:
        """Classify every item against *previous* (see :meth:`classify_item`)."""
        seen = _SeenIndex.build(previous.variants)
        return [self._classify(item, seen, previous.stock_buckets) for item in items]

    def classify_item(
        self,
        item: SaleItem,
        prev_seen: set[str],
        prev_buckets: dict[str, str],
    ) -> VariantChanges:
        """Return ``(variant_changes, previous_discount)`` for *item*.

        ``variant_changes[i]`` lists every change reason applicable to the
        variant at index *i*.  ``previous_discount`` is the highest prior
        discount observed for any variant of this product (used by
        notification channels to render ``"PRICE DROP X% → Y%"``).
        """
        return self._classify(item, _SeenIndex.build(prev_seen), prev_buckets)

    def _classify(
        self,
        item: SaleItem,
        seen: _SeenIndex,
        prev_buckets: dict[str, str],
    ) -> VariantChanges:
        product_seen_before = item.product_id in seen.product_ids
        new_discount = item.discount_percentage if item.has_known_discount else None
        previous_discounts: list[float] = []
        changes: list[list[ChangeReason]] = [[] for _ in item.product_urls]

        for idx, color, size in self._variant_codes(item):
            # Mirror current_variant_keys: a suppressed low-stock variant is
            # never persisted, so tagging it would re-fire NEW on every run.
            if self._is_suppressed(item, idx):
                continue
            reasons = changes[idx]
            key = _bucket_key(item.product_id, color, size)
            prior_discounts = seen.discounts_by_variant.get(key)

            if not product_seen_before:
                reasons.append(ChangeReason.NEW)
            elif prior_discounts is None:
                reasons.append(ChangeReason.NEW_VARIANT)

            if prior_discounts and new_discount is not None:
                previous_discounts.extend(prior_discounts)
                if new_discount > max(prior_discounts):
                    reasons.append(ChangeReason.PRICE_DROP)
                elif new_discount < min(prior_discounts):
                    reasons.append(ChangeReason.PRICE_RISE)

            transition = (prev_buckets.get(key), self._current_bucket(item, idx))
            if transition in _RESTOCK_TRANSITIONS:
                reasons.append(ChangeReason.RESTOCKED)

        previous_discount = max(previous_discounts) if previous_discounts else None
        return changes, previous_discount

    # ------------------------------------------------------------------
    # Snapshot update
    # ------------------------------------------------------------------

    def advance(
        self,
        previous: StateSnapshot,
        items: list[SaleItem],
        *,
        now: datetime | None = None,
        complete: bool = True,
    ) -> StateSnapshot:
        """Return the snapshot to persist after a check that observed *items*.

        Seen keys accumulate (only TTL pruning on save drops them).  Every
        observed variant gets a fresh ``last_seen`` and, when its stock is
        known, its current bucket — unknown stock keeps the recorded bucket
        so a failed stock lookup can't fake a restock later.  Previously
        tracked variants that were not observed are marked ``oos`` once,
        which lets a later reappearance count as RESTOCKED — unless the
        check was not *complete* (a listing page failed), in which case
        they keep their last known stock.
        """
        now_iso = (now or datetime.now(UTC)).isoformat()
        variants = set(previous.variants)
        buckets = dict(previous.stock_buckets)
        last_seen = dict(previous.last_seen)
        observed: set[str] = set()

        for item in items:
            variants |= self.current_variant_keys(item)
            for idx, color, size in self._variant_codes(item):
                key = _bucket_key(item.product_id, color, size)
                observed.add(key)
                last_seen[key] = now_iso
                bucket = self._current_bucket(item, idx)
                if bucket is not None:
                    buckets[key] = bucket

        if complete:
            for key, bucket in previous.stock_buckets.items():
                if key not in observed and bucket != STOCK_OOS:
                    buckets[key] = STOCK_OOS
                    last_seen[key] = now_iso

        return StateSnapshot(variants=variants, stock_buckets=buckets, last_seen=last_seen)
