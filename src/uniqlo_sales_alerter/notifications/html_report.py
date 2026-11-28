"""HTML report notification channel — writes a local report and opens it in the browser."""

from __future__ import annotations

import html
import logging
import webbrowser
from datetime import UTC, datetime
from functools import cache
from importlib.resources import files
from pathlib import Path

from uniqlo_sales_alerter.models.products import SaleItem
from uniqlo_sales_alerter.notifications.base import (
    FAVICON_LINK,
    PROJECT_URL,
    DealActions,
    format_price,
    format_rating,
    format_stock_suffix,
    resolve_color_image,
    unique_colors,
    variant_change_text,
)

logger = logging.getLogger(__name__)

_CSS_PATH = ("static", "report.css")
_REPORTS_DIR_NAME = "reports"
_WATCH_GLYPHS = {"Watch": "&#9734;", "Unwatch": "&#9733;"}  # ☆ / ★


@cache
def _report_css() -> str:
    return files("uniqlo_sales_alerter").joinpath(*_CSS_PATH).read_text(encoding="utf-8").rstrip()


def _stock_inline_html(qty: int, status: str, threshold: int) -> tuple[str, bool]:
    """Return ``(inner_html, is_low)`` for a stock count inside a size chip.

    ``inner_html`` is empty when stock data is unavailable so chips stay clean.
    """
    stock_text, is_low = format_stock_suffix(qty, status, threshold)
    if not stock_text:
        return "", False
    return f'<span class="stock-qty">{html.escape(stock_text)}</span>', is_low


def _size_chip(deal: SaleItem, idx: int, size_label: str, url: str, threshold: int) -> str:
    variant = deal.variant_at(idx)
    stock_span, is_low = _stock_inline_html(variant.quantity, variant.status, threshold)
    css_class = "size-chip low-stock" if is_low else "size-chip"
    change_text = variant_change_text(deal, idx)
    change_span = (
        f'<span class="change-tag">{html.escape(change_text)}</span>' if change_text else ""
    )
    return (
        f'<a class="{css_class}" href="{url}" target="_blank">'
        f"{html.escape(size_label)}{stock_span}{change_span}</a>"
    )


def _price_row(deal: SaleItem) -> str:
    price = format_price(deal)
    if price.show_strikethrough:
        return (
            f'<span class="price-old">{price.original_text}</span>'
            f'<span class="arrow">&rarr;</span>'
            f'<span class="price-sale">{price.sale_text}</span>'
            f'<span class="discount">{price.discount_label}</span>'
        )
    if price.show_sale_badge:
        return (
            f'<span class="price-sale">{price.sale_text}</span>'
            f'<span class="discount">{price.discount_label}</span>'
        )
    return f'<span class="price-sale">{price.sale_text}</span>'


def _render_card(
    deal: SaleItem,
    index: int,
    server_url: str = "",
    low_stock_threshold: int = 0,
) -> str:
    """Render a single deal as an HTML card fragment."""
    safe_name = html.escape(deal.name)
    watched = '<span class="badge-watched">WATCHED</span>' if deal.is_watched else ""
    first_url = deal.product_urls[0] if deal.product_urls else ""
    best_image = resolve_color_image(first_url, deal.color_images, deal.image_url)
    img = (
        f'<img src="{best_image}" alt="{safe_name}" loading="lazy"/>'
        if best_image
        else '<div class="no-img">No image</div>'
    )
    if best_image and first_url:
        img = f'<a href="{first_url}" target="_blank">{img}</a>'

    actions = DealActions(deal, server_url)
    toggle_label, toggles = actions.watch_toggle
    toggle_urls = dict(toggles)
    size_parts: list[str] = []
    for idx, (size_label, url) in enumerate(zip(deal.available_sizes, deal.product_urls)):
        chip = _size_chip(deal, idx, size_label, url, low_stock_threshold)
        if toggle_url := toggle_urls.get(size_label):
            chip += (
                f'<a class="watch-chip" href="{toggle_url}" target="_blank" '
                f'title="{toggle_label} {html.escape(size_label)}">'
                f"{_WATCH_GLYPHS[toggle_label]}</a>"
            )
        size_parts.append(chip)
    size_links = " ".join(size_parts) or html.escape(", ".join(deal.available_sizes))

    action_row = (
        '<div class="actions-row">'
        f'<a class="action-btn action-ignore" href="{actions.ignore_url}" '
        'target="_blank">Ignore</a>'
        "</div>"
        if actions.ignore_url else ""
    )
    colors = unique_colors(deal)
    color_row = (
        f'<div class="color-label">{" &middot; ".join(html.escape(c) for c in colors)}</div>'
        if colors else ""
    )
    rating_text = format_rating(deal)
    rating_row = f'<div class="rating">{html.escape(rating_text)}</div>' if rating_text else ""

    return f"""
        <div class="card">
            <div class="card-img">{img}</div>
            <div class="card-body">
                <div class="card-title">
                    <span class="index">{index}.</span> {safe_name} {watched}
                </div>
                {color_row}
                {rating_row}
                <div class="price-row">
                    {_price_row(deal)}
                </div>
                <div class="sizes">{size_links}</div>
                {action_row}
            </div>
        </div>"""


def _build_report(
    deals: list[SaleItem],
    generated_at: datetime,
    server_url: str = "",
    low_stock_threshold: int = 0,
    ignored_keywords: list[str] | None = None,
) -> str:
    """Build a self-contained HTML page styled in Uniqlo corporate identity."""
    cards = "".join(
        _render_card(deal, index, server_url, low_stock_threshold)
        for index, deal in enumerate(deals, 1)
    )
    timestamp = generated_at.strftime("%Y-%m-%d %H:%M UTC")
    settings_link = (
        f' &middot; <a href="{server_url}/settings"'
        f' style="text-decoration:none;color:inherit;">Settings</a>'
        if server_url else ""
    )
    keywords_line = (
        "<br/>Ignored keywords: " + ", ".join(html.escape(kw) for kw in ignored_keywords)
        if ignored_keywords else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>UNIQLO Sale Alert — {len(deals)} deal(s)</title>
{FAVICON_LINK}
<style>
{_report_css()}
</style>
</head>
<body>
<header>
  <div class="logo">UNIQLO</div>
  <div class="subtitle">Sale Alert &mdash; {len(deals)} deal(s)</div>
</header>
<div class="stats">
  <span><strong>{len(deals)}</strong> matching deals</span>
  <span>Generated <strong>{timestamp}</strong></span>
</div>
<div class="grid">
{cards}
</div>
<footer>Powered by <a href="{PROJECT_URL}"
  style="text-decoration:none;color:inherit;"><span>UNIQLO</span> Sales Alerter</a>{
  settings_link}{keywords_line}</footer>
</body>
</html>"""


class HtmlReportNotifier:
    """Writes an HTML report to ``./reports`` (or *output_dir*) and opens it in a browser."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        output_dir: str | None = None,
        server_url: str = "",
        low_stock_threshold: int = 0,
        ignored_keywords: list[str] | None = None,
    ) -> None:
        self._enabled = enabled
        self._output_dir = output_dir
        self._server_url = server_url
        self._low_stock_threshold = low_stock_threshold
        self._ignored_keywords = ignored_keywords or []

    def is_enabled(self) -> bool:
        return self._enabled

    async def send(self, deals: list[SaleItem]) -> None:
        """Write the report for *deals* and open it in the default browser."""
        if not deals:
            print("\n  No deals to display.\n")
            return

        now = datetime.now(UTC)
        report = _build_report(
            deals,
            now,
            server_url=self._server_url,
            low_stock_threshold=self._low_stock_threshold,
            ignored_keywords=self._ignored_keywords,
        )

        out_dir = Path(self._output_dir) if self._output_dir else Path.cwd() / _REPORTS_DIR_NAME
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"uniqlo_deals_{now:%Y%m%d_%H%M%S}.html"
        path.write_text(report, encoding="utf-8")

        print(f"\n  HTML report saved to: {path}")
        webbrowser.open(path.as_uri())
        logger.info("HTML report written to %s", path)
