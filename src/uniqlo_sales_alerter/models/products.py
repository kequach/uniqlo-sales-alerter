"""Pydantic models for Uniqlo API responses and application-level sale items."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from functools import lru_cache
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse

from pydantic import BaseModel, Field

_DEFAULT_CURRENCY = "€"
DEFAULT_PRICE_GROUP = "00"
_LOW_STOCK_STATUS = "LOW_STOCK"
AVAILABLE_STOCK_STATUSES = frozenset({"IN_STOCK", _LOW_STOCK_STATUS})
_ALPHA_PREFIX_RE = re.compile(r"^[A-Z]+")

StockBucket = Literal["in", "low", "oos"]
STOCK_IN: StockBucket = "in"
STOCK_LOW: StockBucket = "low"
STOCK_OOS: StockBucket = "oos"


class ChangeReason(StrEnum):
    """Why a variant is being reported in a notification."""

    NEW = "NEW"
    NEW_VARIANT = "NEW_VARIANT"
    PRICE_DROP = "PRICE_DROP"
    PRICE_RISE = "PRICE_RISE"
    RESTOCKED = "RESTOCKED"


# ---------------------------------------------------------------------------
# Stock helpers
# ---------------------------------------------------------------------------


def is_low_stock(qty: int, status: str, threshold: int) -> bool:
    """Return *True* when a variant should be treated as low stock.

    The user-specified *threshold* is authoritative when positive: a
    variant is "low" iff its remaining quantity is positive and at or
    below *threshold*, irrespective of the API's own ``LOW_STOCK`` flag.
    This prevents the Uniqlo backend (which uses an undocumented internal
    threshold) from overriding an explicit user preference such as
    "alert me only when fewer than 5 are left".

    When *threshold* is ``0`` (i.e. the user has explicitly disabled the
    numeric comparison), the API's ``statusCode == "LOW_STOCK"`` flag is
    used as the sole signal.  Unknown stock (``qty <= 0``) is never
    treated as low so missing data can't spuriously fire alerts.
    """
    if threshold > 0:
        return 0 < qty <= threshold
    return status == _LOW_STOCK_STATUS


def stock_bucket(qty: int, status: str, threshold: int) -> StockBucket | None:
    """Classify a variant's stock as ``"in"``, ``"low"``, or ``"oos"``.

    Returns ``None`` when the variant carries no stock data at all (its
    stock lookup failed and the listing data was kept), so the state diff
    can keep the previously recorded bucket instead of inventing an
    out-of-stock → in-stock transition on the next successful check.
    """
    if is_low_stock(qty, status, threshold):
        return STOCK_LOW
    if qty > 0 or status in AVAILABLE_STOCK_STATUSES:
        return STOCK_IN
    if status:
        return STOCK_OOS
    return None


# ---------------------------------------------------------------------------
# Variant types and URL helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StockVariant:
    """A single in-stock colour+size variant picked by stock verification."""

    color_display_code: str
    size_display_code: str
    color_name: str
    quantity: int
    status: str


@lru_cache(maxsize=4096)
def parse_variant_codes(url: str) -> tuple[str, str]:
    """Extract ``(color, size)`` display codes from a Uniqlo product URL.

    Handles both URL styles:

    * ``colorDisplayCode``/``sizeDisplayCode`` — returned as-is.
    * ``colorCode``/``sizeCode`` (e.g. ``COL09``/``SMA003``, still accepted
      by the storefront and used by pre-1.7 PH/TH configs) — the alphabetic
      prefix is stripped so the result is always in short display-code form.

    Cached because every check parses each variant URL several times
    (state keys, change tags, images, action links).
    """
    params = parse_qs(urlparse(url).query)

    color = params.get("colorDisplayCode", [""])[0]
    if not color:
        color = _ALPHA_PREFIX_RE.sub("", params.get("colorCode", [""])[0])

    size = params.get("sizeDisplayCode", [""])[0]
    if not size:
        size = _ALPHA_PREFIX_RE.sub("", params.get("sizeCode", [""])[0])

    return color, size


def build_product_url(
    base: str,
    product_id: str,
    price_group: str,
    color: str = "",
    size: str = "",
) -> str:
    """Build a Uniqlo product page URL, optionally preselecting a variant.

    ``base`` is :pyattr:`AppConfig.product_page_base` (e.g.
    ``https://www.uniqlo.com/de/de/products``); *color* and *size* are
    display codes such as ``09`` and ``003``.
    """
    params = [
        f"{name}={value}"
        for name, value in (("colorDisplayCode", color), ("sizeDisplayCode", size))
        if value
    ]
    query = f"?{'&'.join(params)}" if params else ""
    return f"{base}/{product_id}/{price_group}{query}"


# ---------------------------------------------------------------------------
# Uniqlo Commerce API response models (partial — only fields we need)
# ---------------------------------------------------------------------------


class UniqloPrice(BaseModel):
    """A price with an optional currency descriptor."""

    value: float
    currency: dict[str, str] | None = None


class UniqloPriceInfo(BaseModel):
    """Base and optional promotional price for a product."""

    base: UniqloPrice
    promo: UniqloPrice | None = None


class UniqloSize(BaseModel):
    """A single size option: its label (e.g. ``M``) and display code (``004``)."""

    name: str
    display_code: str = Field(default="", alias="displayCode")


class UniqloProduct(BaseModel, populate_by_name=True):
    """A product from the Uniqlo listing API."""

    product_id: str = Field(alias="productId")
    name: str = ""
    gender_category: str = Field(default="", alias="genderCategory")
    prices: UniqloPriceInfo
    sizes: list[UniqloSize] = Field(default_factory=list)
    images: dict[str, Any] = Field(default_factory=dict)
    price_group: str = Field(default="", alias="priceGroup")
    rating: dict[str, Any] = Field(default_factory=dict)
    representative_color_display_code: str = Field(
        default="", alias="representativeColorDisplayCode"
    )

    @property
    def is_on_sale(self) -> bool:
        """True when a promo price below the base price is set."""
        promo = self.prices.promo
        return promo is not None and promo.value < self.prices.base.value

    @property
    def discount_percentage(self) -> float:
        """Discount relative to the base price, rounded to 0.1 (``0`` when not on sale)."""
        base = self.prices.base.value
        promo = self.prices.promo
        if promo is None or base <= 0 or promo.value >= base:
            return 0.0
        return round((base - promo.value) / base * 100, 1)

    @property
    def color_image_map(self) -> dict[str, str]:
        """Map of colour display code to main image URL."""
        return {
            color_code: detail["image"]
            for color_code, detail in self.images.get("main", {}).items()
            if isinstance(detail, dict) and "image" in detail
        }

    @property
    def main_image_url(self) -> str | None:
        """The first main image, used when no colour-specific image applies."""
        return next(iter(self.color_image_map.values()), None)

    @property
    def currency_symbol(self) -> str:
        """Currency symbol of the base price (``€`` when the API omits it)."""
        currency = self.prices.base.currency or {}
        return currency.get("symbol", _DEFAULT_CURRENCY)


class UniqloPagination(BaseModel):
    """Pagination block of a listing response."""

    total: int = 0
    offset: int = 0
    count: int = 0


class UniqloApiResult(BaseModel):
    """``result`` payload of a listing response."""

    items: list[UniqloProduct] = Field(default_factory=list)
    pagination: UniqloPagination = Field(default_factory=UniqloPagination)


class UniqloApiResponse(BaseModel):
    """Envelope of a listing response (``status`` is ``"ok"`` on success)."""

    status: str = ""
    result: UniqloApiResult = Field(default_factory=UniqloApiResult)


# ---------------------------------------------------------------------------
# Application-level models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VariantInfo:
    """Per-variant data extracted from the parallel lists in :class:`SaleItem`."""

    size: str
    url: str
    color_name: str
    quantity: int
    status: str


class SaleItem(BaseModel):
    """A product that passed all configured filters.

    ``available_sizes``, ``product_urls``, ``color_names``,
    ``stock_quantities``, ``stock_statuses`` and ``variant_changes`` are
    parallel per-variant lists; the stock lists stay empty when stock data
    is unavailable.  Use :meth:`variant_at` for safe positional access.
    """

    product_id: str
    name: str
    original_price: float
    sale_price: float
    currency_symbol: str = _DEFAULT_CURRENCY
    discount_percentage: float
    gender: str
    available_sizes: list[str]
    image_url: str | None = None
    color_images: dict[str, str] = Field(default_factory=dict)
    product_urls: list[str] = Field(default_factory=list)
    color_names: list[str] = Field(default_factory=list)
    stock_quantities: list[int] = Field(default_factory=list)
    stock_statuses: list[str] = Field(default_factory=list)
    price_group: str = ""
    rating_average: float | None = None
    rating_count: int | None = None
    is_watched: bool = False
    has_known_discount: bool = True
    variant_changes: list[list[ChangeReason]] = Field(default_factory=list)
    previous_discount: float | None = None

    def variant_at(self, index: int) -> VariantInfo:
        """Return variant data at *index* with safe defaults for sparse lists."""

        def _at(values: list[Any], default: Any) -> Any:
            return values[index] if index < len(values) else default

        return VariantInfo(
            size=_at(self.available_sizes, ""),
            url=_at(self.product_urls, ""),
            color_name=_at(self.color_names, ""),
            quantity=_at(self.stock_quantities, 0),
            status=_at(self.stock_statuses, ""),
        )


class SaleCheckResult(BaseModel):
    """Result of a single sale-check run."""

    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    total_products_scanned: int = 0
    total_on_sale: int = 0
    matching_deals: list[SaleItem] = Field(default_factory=list)
    new_deals: list[SaleItem] = Field(default_factory=list)
