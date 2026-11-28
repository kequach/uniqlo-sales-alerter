"""Console notification channel — prints deals to stdout for preview/dry-run."""

from __future__ import annotations

import sys

from uniqlo_sales_alerter.models.products import SaleItem
from uniqlo_sales_alerter.notifications.base import (
    PROJECT_URL,
    TAG_SEPARATOR,
    DealActions,
    format_price,
    format_rating,
    format_stock_suffix,
    unique_colors,
    variant_change_text,
)

_USE_COLOR = hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
_INDENT = "     "
_RULE = "=" * 60

# ANSI SGR codes
_BOLD = "1"
_DIM = "2"
_STRIKE = "9"
_LOW_STOCK = "31;1"
_PRICE = "32;1"
_DISCOUNT = "32"
_HIGHLIGHT = "33"
_CHANGE_TAG = "33;1"
_COLOR_NAME = "35"
_SIZE = "36"
_BANNER = "1;36"


def _ansi(code: str, text: str) -> str:
    """Wrap *text* in ANSI escape codes (no-op when stdout is not a TTY)."""
    return f"\033[{code}m{text}\033[0m" if _USE_COLOR else text


def _price_line(deal: SaleItem) -> str:
    price = format_price(deal)
    if price.show_strikethrough:
        return (
            f"{_ansi(_STRIKE, price.original_text)}"
            f" -> {_ansi(_PRICE, price.sale_text)}"
            f"  {_ansi(_DISCOUNT, f'({price.discount_label})')}"
        )
    if price.show_sale_badge:
        return f"{_ansi(_PRICE, price.sale_text)}  {_ansi(_DISCOUNT, f'({price.discount_label})')}"
    return price.sale_text


def _size_line(deal: SaleItem, idx: int, size: str, url: str, threshold: int) -> str:
    variant = deal.variant_at(idx)
    stock_text, is_low = format_stock_suffix(variant.quantity, variant.status, threshold)
    stock = _ansi(_LOW_STOCK if is_low else _DIM, f"  ({stock_text})") if stock_text else ""
    change_text = variant_change_text(deal, idx)
    change = f"  {_ansi(_CHANGE_TAG, f'[{change_text}]')}" if change_text else ""
    return f"{_ansi(_SIZE, size):>8s}  {url}{stock}{change}"


def _format_deal(
    deal: SaleItem,
    index: int,
    server_url: str = "",
    low_stock_threshold: int = 0,
) -> str:
    """Render one deal as an indented, optionally colourised text block."""
    watched = _ansi(_HIGHLIGHT, " [WATCHED]") if deal.is_watched else ""
    lines = [_ansi(_BOLD, f"  {index}. {deal.name}") + watched, _INDENT + _price_line(deal)]

    if rating_text := format_rating(deal):
        lines.append(_INDENT + _ansi(_HIGHLIGHT, rating_text))
    if colors := unique_colors(deal):
        lines.append(f"{_INDENT}Color: {_ansi(_COLOR_NAME, TAG_SEPARATOR.join(colors))}")
    lines.extend(
        _INDENT + _size_line(deal, idx, size, url, low_stock_threshold)
        for idx, (size, url) in enumerate(zip(deal.available_sizes, deal.product_urls))
    )

    actions = DealActions(deal, server_url)
    if actions.ignore_url:
        lines.append(_INDENT + _ansi(_DIM, f"[Ignore] {actions.ignore_url}"))
        label, toggles = actions.watch_toggle
        lines.extend(
            _INDENT + _ansi(_DIM, f"[{label} {size}] {action_url}")
            for size, action_url in toggles
        )
    return "\n".join(lines)


class ConsoleNotifier:
    """Prints deal summaries to stdout. Used in preview / dry-run mode."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        server_url: str = "",
        low_stock_threshold: int = 0,
        ignored_keywords: list[str] | None = None,
    ) -> None:
        self._enabled = enabled
        self._server_url = server_url
        self._low_stock_threshold = low_stock_threshold
        self._ignored_keywords = ignored_keywords or []

    def is_enabled(self) -> bool:
        return self._enabled

    async def send(self, deals: list[SaleItem]) -> None:
        """Print a banner, one block per deal, and the footer links to stdout."""
        if not deals:
            print("\n  No deals to display.\n")
            return

        print(_ansi(_BANNER, f"\n{_RULE}"))
        print(_ansi(_BANNER, f"  Uniqlo Sale Alert — {len(deals)} deal(s)"))
        print(_ansi(_BANNER, _RULE))

        for index, deal in enumerate(deals, 1):
            print()
            print(_format_deal(
                deal, index,
                server_url=self._server_url,
                low_stock_threshold=self._low_stock_threshold,
            ))

        print()
        print(_ansi(_DIM, f"  {PROJECT_URL}"))
        if self._server_url:
            print(_ansi(_DIM, f"  Settings: {self._server_url}/settings"))
        if self._ignored_keywords:
            print(_ansi(_DIM, f"  Ignored keywords: {', '.join(self._ignored_keywords)}"))
        print()
