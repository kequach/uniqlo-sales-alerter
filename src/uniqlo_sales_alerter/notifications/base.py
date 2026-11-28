"""Protocol and shared helpers for notification channels.

Every channel (email, Telegram, console, HTML report) renders the same
information; the business logic for prices, stock labels, ratings, change
tags, colour images and action links lives here once, and channels only
decide how to style it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from urllib.parse import quote

from uniqlo_sales_alerter.models.products import (
    ChangeReason,
    SaleItem,
    is_low_stock,
    parse_variant_codes,
)

PROJECT_URL = "https://github.com/kequach/uniqlo-sales-alerter"

FAVICON_LINK = (
    '<link rel="icon" href="data:image/svg+xml,'
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
    "<path d='M4 15.5 15.5 4H28a1 1 0 0 1 1 1v12.5"
    "L17.5 29a2 2 0 0 1-2.8 0L4 18.3a2 2 0 0 1 0-2.8z'"
    " fill='%23ED1D24'/>"
    "<circle cx='23' cy='9' r='2.5' fill='%23fff'/>"
    '</svg>"/>'
)

TAG_SEPARATOR = " \u00b7 "


class NotificationError(Exception):
    """A channel failed for a reason it has already diagnosed.

    The dispatcher logs the message on one line instead of a traceback;
    any other exception is treated as a bug and logged with its traceback.
    """


@runtime_checkable
class Notifier(Protocol):
    """Structural interface for notification channels.

    Any class with matching ``send`` and ``is_enabled`` signatures is
    automatically considered a ``Notifier`` — no inheritance required.
    """

    def is_enabled(self) -> bool:
        """True when the channel is switched on and fully configured."""
        ...

    async def send(self, deals: list[SaleItem]) -> None:
        """Deliver *deals*; raise :class:`NotificationError` for diagnosed failures."""
        ...


# ---------------------------------------------------------------------------
# Prices, stock and ratings
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FormattedPrice:
    """Channel-agnostic price data pre-computed from a :class:`SaleItem`.

    Exactly one of three states applies: a known discount (strikethrough
    original price plus ``-X%``), an unknown discount (a ``Sale`` badge),
    or no discount at all (just the price).
    """

    sale_text: str
    original_text: str
    discount_label: str
    show_strikethrough: bool
    show_sale_badge: bool


def format_price(deal: SaleItem) -> FormattedPrice:
    """Derive display-ready price fields from *deal*."""
    symbol = deal.currency_symbol
    sale = f"{symbol}{deal.sale_price:.2f}"
    if not deal.has_known_discount:
        return FormattedPrice(
            sale_text=sale, original_text="", discount_label="Sale",
            show_strikethrough=False, show_sale_badge=True,
        )
    if deal.discount_percentage > 0:
        return FormattedPrice(
            sale_text=sale,
            original_text=f"{symbol}{deal.original_price:.2f}",
            discount_label=f"-{deal.discount_percentage:.0f}%",
            show_strikethrough=True,
            show_sale_badge=False,
        )
    return FormattedPrice(
        sale_text=sale, original_text="", discount_label="",
        show_strikethrough=False, show_sale_badge=False,
    )


def format_stock_suffix(
    qty: int, status: str, threshold: int,
) -> tuple[str, bool]:
    """Return ``(text, is_low)`` for a single variant's stock cell.

    ``text`` is empty when stock data is unavailable (``qty <= 0`` and
    status is not ``LOW_STOCK``); channels should render nothing in that
    case.  Callers decide how to style the low-stock text — this helper
    only provides the raw label and a boolean.
    """
    low = is_low_stock(qty, status, threshold)
    if low and qty > 0:
        return f"{qty}, low stock", True
    if low:
        return "low stock", True
    if qty > 0:
        return f"{qty}", False
    return "", False


def format_rating(deal: SaleItem) -> str | None:
    """Return a channel-agnostic rating string, or *None* when no ratings.

    Example: ``"★ 4.3 (127 reviews)"``.  Only renders when the product has
    at least one rating so brand-new items aren't polluted with empty stars.
    """
    count = deal.rating_count or 0
    if count <= 0 or deal.rating_average is None:
        return None
    noun = "review" if count == 1 else "reviews"
    return f"★ {deal.rating_average:.1f} ({count} {noun})"


def unique_colors(deal: SaleItem) -> list[str]:
    """Deduplicated, non-empty colour names preserving insertion order."""
    return list(dict.fromkeys(name for name in deal.color_names if name))


# ---------------------------------------------------------------------------
# Colour-aware image resolution
#
# The listing API often returns images only for the representative colour,
# but stock verification may assign a different in-stock colour to a variant.
# These helpers ensure each notification channel displays the photo matching
# the variant's actual colour, using two strategies:
#
#   1. Exact lookup — ``color_images`` maps colour display codes to URLs
#      (populated from the listing API's ``images.main``).
#   2. CDN derivation — when the exact code isn't in the map, the colour
#      portion of a known CDN URL is substituted
#      (``…/eugoods_09_… → …/eugoods_01_…``).
# ---------------------------------------------------------------------------

_COLOR_IN_CDN_URL = re.compile(r"(goods_)\d{2}(_)")


def _derive_color_image(existing_url: str, target_color: str) -> str | None:
    """Derive an image URL for *target_color* from an existing Uniqlo CDN URL.

    The CDN encodes the colour display code in the filename, e.g.
    ``…/eugoods_09_485476_3x4.jpg``.  This substitutes the colour portion
    so the notification shows the correct variant photo.

    Returns *None* if *existing_url* doesn't match the expected pattern.
    """
    result, count = _COLOR_IN_CDN_URL.subn(
        rf"\g<1>{target_color}\2", existing_url, count=1,
    )
    return result if count else None


def resolve_color_image(
    url: str,
    color_images: dict[str, str],
    fallback: str | None,
) -> str | None:
    """Pick the product image matching the variant URL's colour code.

    Resolution order:

    1. Parse ``colorDisplayCode`` from *url* and look it up in *color_images*.
    2. If the code is absent from the map, derive the URL from an existing
       entry via :func:`_derive_color_image` (CDN colour substitution).
    3. Return *fallback* (typically the listing's first/representative image).
    """
    if not (color_images and url):
        return fallback
    color_code, _ = parse_variant_codes(url)
    if not color_code:
        return fallback
    if color_code in color_images:
        return color_images[color_code]
    any_url = next(iter(color_images.values()))
    return _derive_color_image(any_url, color_code) or fallback


# ---------------------------------------------------------------------------
# Per-variant change tags
# ---------------------------------------------------------------------------

# Render order — most informative first so the tag bar reads predictably.
_REASON_ORDER: tuple[ChangeReason, ...] = (
    ChangeReason.NEW,
    ChangeReason.NEW_VARIANT,
    ChangeReason.RESTOCKED,
    ChangeReason.PRICE_DROP,
    ChangeReason.PRICE_RISE,
)

_REASON_LABELS: dict[ChangeReason, str] = {
    ChangeReason.NEW: "NEW",
    ChangeReason.NEW_VARIANT: "NEW VARIANT",
    ChangeReason.RESTOCKED: "RESTOCKED",
    ChangeReason.PRICE_DROP: "PRICE DROP",
    ChangeReason.PRICE_RISE: "PRICE RISE",
}

_PRICE_REASONS = frozenset({ChangeReason.PRICE_DROP, ChangeReason.PRICE_RISE})


def format_change_tags(
    reasons: list[ChangeReason],
    *,
    previous_discount: float | None = None,
    new_discount: float | None = None,
) -> list[str]:
    """Render *reasons* as plain-text labels, de-duplicated, in a fixed order.

    For PRICE_DROP/PRICE_RISE, when both discounts are known the label is
    augmented with ``"X% → Y%"``.  Channels join the returned labels
    with their own separator (e.g. ``" · "``).
    """
    present = set(reasons)
    show_delta = previous_discount is not None and new_discount is not None
    labels: list[str] = []
    for reason in _REASON_ORDER:
        if reason not in present:
            continue
        label = _REASON_LABELS[reason]
        if reason in _PRICE_REASONS and show_delta:
            label = f"{label} {previous_discount:.0f}% \u2192 {new_discount:.0f}%"
        labels.append(label)
    return labels


def variant_change_text(deal: SaleItem, idx: int) -> str:
    """Joined change tags for the variant at *idx* (``""`` when unchanged)."""
    if idx >= len(deal.variant_changes) or not deal.variant_changes[idx]:
        return ""
    tags = format_change_tags(
        deal.variant_changes[idx],
        previous_discount=deal.previous_discount,
        new_discount=deal.discount_percentage if deal.has_known_discount else None,
    )
    return TAG_SEPARATOR.join(tags)


# ---------------------------------------------------------------------------
# Action links (Ignore / Watch / Unwatch)
# ---------------------------------------------------------------------------


class DealActions:
    """Pre-built action URLs for a single deal.

    Everything is empty when no ``server_url`` is configured.
    ``watch_urls`` and ``unwatch_urls`` pair each size label with its
    action URL; ``unwatch_urls`` is only populated for watched deals.
    """

    __slots__ = ("ignore_url", "unwatch_urls", "watch_urls")

    def __init__(self, deal: SaleItem, server_url: str) -> None:
        self.ignore_url = ""
        self.watch_urls: list[tuple[str, str]] = []
        self.unwatch_urls: list[tuple[str, str]] = []
        if not server_url:
            return

        base = f"{server_url}/actions"
        product_id = quote(deal.product_id, safe="")
        name = quote(deal.name, safe="")
        self.ignore_url = f"{base}/ignore/{product_id}?name={name}"
        for size_label, product_url in zip(deal.available_sizes, deal.product_urls):
            self.watch_urls.append((
                size_label,
                f"{base}/watch/{product_id}?name={name}&url={quote(product_url, safe='')}",
            ))
            if deal.is_watched:
                color, size = parse_variant_codes(product_url)
                self.unwatch_urls.append((
                    size_label,
                    f"{base}/unwatch/{product_id}?name={name}"
                    f"&color={quote(color, safe='')}&size={quote(size, safe='')}",
                ))

    @property
    def watch_toggle(self) -> tuple[str, list[tuple[str, str]]]:
        """``("Unwatch", unwatch_urls)`` for watched deals, else ``("Watch", watch_urls)``."""
        if self.unwatch_urls:
            return "Unwatch", self.unwatch_urls
        return "Watch", self.watch_urls
