"""Telegram notification channel using the Bot API."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import TYPE_CHECKING

import telegram
from telegram.error import Forbidden, InvalidToken, RetryAfter, TelegramError

from uniqlo_sales_alerter.models.products import SaleItem
from uniqlo_sales_alerter.notifications.base import (
    PROJECT_URL,
    TAG_SEPARATOR,
    DealActions,
    NotificationError,
    format_price,
    format_rating,
    format_stock_suffix,
    resolve_color_image,
    unique_colors,
    variant_change_text,
)

if TYPE_CHECKING:
    from uniqlo_sales_alerter.config import TelegramChannelConfig

logger = logging.getLogger(__name__)

_PARSE_MODE = "MarkdownV2"
_MARKDOWN_V2_ESCAPES = str.maketrans({char: f"\\{char}" for char in r"\_*[]()~`>#+-=|{}.!"})
_MAX_FLOOD_WAIT_SECONDS = 60.0


def _escape_md(text: str) -> str:
    """Escape characters reserved by Telegram MarkdownV2."""
    return text.translate(_MARKDOWN_V2_ESCAPES)


def _size_link(
    size_label: str, url: str, qty: int, status: str, threshold: int,
    change_tag: str = "",
) -> str:
    """Render a single size as a MarkdownV2 link with optional stock suffix."""
    stock_text, is_low = format_stock_suffix(qty, status, threshold)
    parts = [size_label]
    if stock_text:
        parts.append(stock_text + (" ⚠" if is_low else ""))
    if change_tag:
        parts.append(change_tag)
    return f"[{_escape_md(TAG_SEPARATOR.join(parts))}]({url})"


def _price_line(deal: SaleItem) -> str:
    price = format_price(deal)
    if price.show_strikethrough:
        return (
            f"~{_escape_md(price.original_text)}~ ➜ {_escape_md(price.sale_text)}"
            f" \\({_escape_md(price.discount_label)}\\)"
        )
    if price.show_sale_badge:
        return f"{_escape_md(price.sale_text)} ✦ {_escape_md(price.discount_label)}"
    return _escape_md(price.sale_text)


def _build_caption(
    deal: SaleItem,
    server_url: str = "",
    low_stock_threshold: int = 0,
    ignored_keywords: list[str] | None = None,
) -> str:
    """Build a MarkdownV2 caption for a single deal."""
    lines: list[str] = []
    if deal.is_watched:
        lines.append("⭐ *Watched item*")
    lines.append(f"*{_escape_md(deal.name)}*")
    if colors := unique_colors(deal):
        lines.append(f"Color: {_escape_md(TAG_SEPARATOR.join(colors))}")
    lines.append(_price_line(deal))
    if rating_text := format_rating(deal):
        lines.append(_escape_md(rating_text))

    size_links = [
        _size_link(
            size_label, url,
            deal.variant_at(idx).quantity, deal.variant_at(idx).status,
            low_stock_threshold, variant_change_text(deal, idx),
        )
        for idx, (size_label, url) in enumerate(zip(deal.available_sizes, deal.product_urls))
    ]
    lines.append(" \\| ".join(size_links) or _escape_md(", ".join(deal.available_sizes)))

    footer = f"[Uniqlo Sales Alerter]({PROJECT_URL})"
    if server_url:
        footer += f" · [Settings]({server_url}/settings)"
    if ignored_keywords:
        footer += f"\nIgnored keywords: {_escape_md(', '.join(ignored_keywords))}"
    lines.append(f"\n{footer}")
    return "\n".join(lines)


def _keyboard(deal: SaleItem, server_url: str) -> telegram.InlineKeyboardMarkup | None:
    """Inline Watch/Unwatch and Ignore buttons (``None`` without a server URL)."""
    actions = DealActions(deal, server_url)
    if not actions.ignore_url:
        return None
    label, toggles = actions.watch_toggle
    rows = [
        [telegram.InlineKeyboardButton(f"{label} {size_label}", url=url)]
        for size_label, url in toggles
    ]
    rows.append([telegram.InlineKeyboardButton("Ignore", url=actions.ignore_url)])
    return telegram.InlineKeyboardMarkup(rows)


def _flood_wait_seconds(error: RetryAfter) -> float:
    delay = error.retry_after
    seconds = delay.total_seconds() if isinstance(delay, timedelta) else float(delay)
    return min(seconds, _MAX_FLOOD_WAIT_SECONDS)


class TelegramNotifier:
    """Sends deal notifications via the Telegram Bot API, one message per deal."""

    def __init__(
        self,
        config: TelegramChannelConfig,
        *,
        server_url: str = "",
        low_stock_threshold: int = 0,
        ignored_keywords: list[str] | None = None,
    ) -> None:
        self._config = config
        self._server_url = server_url
        self._low_stock_threshold = low_stock_threshold
        self._ignored_keywords = ignored_keywords or []

    def is_enabled(self) -> bool:
        return self._config.enabled and bool(self._config.bot_token and self._config.chat_id)

    async def send(self, deals: list[SaleItem]) -> None:
        """Send one photo (or text) message per deal.

        A failing deal is logged and skipped; flood-control responses are
        retried once after the advised delay.  An invalid token or a chat
        the bot may not write to aborts with :class:`NotificationError`,
        since every further message would fail the same way.
        """
        if not deals:
            return

        bot = telegram.Bot(token=self._config.bot_token)
        for deal in deals:
            try:
                await self._send_deal(bot, deal)
            except RetryAfter as exc:
                await asyncio.sleep(_flood_wait_seconds(exc))
                try:
                    await self._send_deal(bot, deal)
                except TelegramError as retry_exc:
                    logger.error("Telegram message for %s failed: %s", deal.product_id, retry_exc)
            except (InvalidToken, Forbidden) as exc:
                raise NotificationError(
                    f"Telegram refused the bot token or chat {self._config.chat_id!r} — {exc}",
                ) from exc
            except TelegramError as exc:
                logger.error("Telegram message for %s failed: %s", deal.product_id, exc)

    async def _send_deal(self, bot: telegram.Bot, deal: SaleItem) -> None:
        caption = _build_caption(
            deal,
            server_url=self._server_url,
            low_stock_threshold=self._low_stock_threshold,
            ignored_keywords=self._ignored_keywords,
        )
        markup = _keyboard(deal, self._server_url)
        photo_url = resolve_color_image(
            deal.product_urls[0] if deal.product_urls else "",
            deal.color_images,
            deal.image_url,
        )
        if photo_url:
            await bot.send_photo(
                chat_id=self._config.chat_id,
                photo=photo_url,
                caption=caption,
                parse_mode=_PARSE_MODE,
                reply_markup=markup,
            )
        else:
            await bot.send_message(
                chat_id=self._config.chat_id,
                text=caption,
                parse_mode=_PARSE_MODE,
                reply_markup=markup,
            )
