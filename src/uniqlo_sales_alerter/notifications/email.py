"""Email notification channel using async SMTP."""

from __future__ import annotations

import html
import logging
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import TYPE_CHECKING

import aiosmtplib

from uniqlo_sales_alerter import __version__
from uniqlo_sales_alerter.models.products import SaleItem
from uniqlo_sales_alerter.notifications.base import (
    PROJECT_URL,
    DealActions,
    NotificationError,
    format_price,
    format_rating,
    format_stock_suffix,
    resolve_color_image,
    variant_change_text,
)

if TYPE_CHECKING:
    from uniqlo_sales_alerter.config import EmailChannelConfig

logger = logging.getLogger(__name__)

_SMTP_TIMEOUT = 30
_IMPLICIT_TLS_PORT = 465

# Email clients ignore <style> blocks, so every style is inline.
_STOCK_STYLE = "color:#999;font-size:.85em;"
_LOW_STOCK_STYLE = (
    "color:#fff;background:#c0392b;font-weight:600;font-size:.85em;"
    "padding:1px 5px;border-radius:2px;"
)
_CHANGE_TAG_STYLE = (
    "color:#fff;background:#ED1D24;font-weight:700;font-size:.75em;"
    "padding:1px 6px;border-radius:2px;letter-spacing:.04em;"
)
_IMAGE_STYLE = "max-width:120px;max-height:160px;border-radius:4px;"


def _expand_to_variants(deal: SaleItem) -> list[SaleItem]:
    """Split *deal* into one ``SaleItem`` per size+colour variant (one email row each).

    Every variant also gets the product photo matching its own colour.
    """
    if len(deal.available_sizes) <= 1 or not deal.product_urls:
        first_url = deal.product_urls[0] if deal.product_urls else ""
        image = resolve_color_image(first_url, deal.color_images, deal.image_url)
        return [deal if image == deal.image_url else deal.model_copy(update={"image_url": image})]

    variants: list[SaleItem] = []
    for idx, (size, url) in enumerate(zip(deal.available_sizes, deal.product_urls)):
        variant = deal.variant_at(idx)
        variants.append(deal.model_copy(update={
            "available_sizes": [size],
            "product_urls": [url],
            "color_names": [variant.color_name],
            "stock_quantities": [variant.quantity],
            "stock_statuses": [variant.status],
            "image_url": resolve_color_image(url, deal.color_images, deal.image_url),
            "variant_changes": deal.variant_changes[idx:idx + 1],
        }))
    return variants


def _size_link_html(
    size_label: str, url: str, qty: int, status: str, threshold: int,
    change_text: str = "",
) -> str:
    """Render a size link with optional stock-suffix and change-tag spans."""
    parts = [f'<a href="{url}">{html.escape(size_label)}</a>']
    stock_text, is_low = format_stock_suffix(qty, status, threshold)
    if stock_text:
        style = _LOW_STOCK_STYLE if is_low else _STOCK_STYLE
        parts.append(f'<span style="{style}">({html.escape(stock_text)})</span>')
    if change_text:
        parts.append(f'<span style="{_CHANGE_TAG_STYLE}">{html.escape(change_text)}</span>')
    return " ".join(parts)


def _price_html(deal: SaleItem) -> str:
    price = format_price(deal)
    if price.show_strikethrough:
        return (
            f'<span style="text-decoration:line-through;color:#999;">'
            f'{price.original_text}</span> &rarr; '
            f'<span style="color:#c0392b;font-weight:bold;">'
            f'{price.sale_text}</span> '
            f'<span style="color:#27ae60;">({price.discount_label})</span>'
        )
    if price.show_sale_badge:
        return (
            f'<span style="color:#c0392b;font-weight:bold;">'
            f'{price.sale_text}</span> '
            f'<span style="color:#27ae60;font-weight:bold;">'
            f'{price.discount_label}</span>'
        )
    return f'<span style="font-weight:bold;">{price.sale_text}</span>'


def _actions_html(deal: SaleItem, server_url: str) -> str:
    actions = DealActions(deal, server_url)
    if not actions.ignore_url:
        return ""
    links = [f'<a href="{actions.ignore_url}" style="color:#999;">Ignore</a>']
    label, toggles = actions.watch_toggle
    if toggles:
        links.append(f'<a href="{toggles[0][1]}" style="color:#c0392b;">{label}</a>')
    return "<br/><small>" + " &middot; ".join(links) + "</small>"


def _variant_row_html(variant: SaleItem, server_url: str, threshold: int) -> str:
    """Render one table row for a single-variant :class:`SaleItem`."""
    safe_name = html.escape(variant.name)
    variant_url = variant.product_urls[0] if variant.product_urls else ""

    image = (
        f'<img src="{variant.image_url}" alt="{safe_name}" style="{_IMAGE_STYLE}" />'
        if variant.image_url else ""
    )
    if image and variant_url:
        image = f'<a href="{variant_url}">{image}</a>'

    watched_badge = ' <span style="color:gold;">⭐ Watched</span>' if variant.is_watched else ""
    color_name = variant.color_names[0] if variant.color_names else ""
    color_html = (
        f"<small>Color: <strong>{html.escape(color_name)}</strong></small><br/>"
        if color_name else ""
    )
    rating_text = format_rating(variant)
    rating_html = (
        f'<small style="color:#888;">{html.escape(rating_text)}</small><br/>'
        if rating_text else ""
    )

    size_links: list[str] = []
    for idx, (size_label, url) in enumerate(zip(variant.available_sizes, variant.product_urls)):
        stock = variant.variant_at(idx)
        size_links.append(_size_link_html(
            size_label, url, stock.quantity, stock.status, threshold,
            variant_change_text(variant, idx),
        ))
    sizes_html = " &middot; ".join(size_links) or ", ".join(variant.available_sizes)

    return f"""
            <tr style="border-bottom:1px solid #eee;">
                <td style="padding:12px;">{image}</td>
                <td style="padding:12px;">
                    <strong>{safe_name}</strong>{watched_badge}<br/>
                    {color_html}
                    {rating_html}
                    {_price_html(variant)}<br/>
                    <small>Size: {sizes_html}</small>
                    {_actions_html(variant, server_url)}
                </td>
            </tr>"""


def _build_html(
    deals: list[SaleItem],
    server_url: str = "",
    low_stock_threshold: int = 0,
    ignored_keywords: list[str] | None = None,
) -> str:
    """Build the HTML email body, expanding each deal into per-variant rows."""
    rows = "".join(
        _variant_row_html(variant, server_url, low_stock_threshold)
        for deal in deals
        for variant in _expand_to_variants(deal)
    )
    settings_link = (
        f' · <a href="{server_url}/settings" style="color:#999;">Settings</a>'
        if server_url else ""
    )
    keywords_line = (
        "<br/>Ignored keywords: " + ", ".join(html.escape(kw) for kw in ignored_keywords)
        if ignored_keywords else ""
    )

    return f"""
    <html><body>
    <h2>Uniqlo Sale Alert — {len(deals)} deal(s) found</h2>
    <table style="border-collapse:collapse;width:100%;max-width:600px;">
        {rows}
    </table>
    <p style="color:#999;font-size:12px;">
        Sent by <a href="{PROJECT_URL}"
        style="color:#999;">Uniqlo Sales Alerter</a> v{__version__}{settings_link}{keywords_line}
    </p>
    </body></html>
    """


class EmailNotifier:
    """Sends deal notifications via SMTP email."""

    def __init__(
        self,
        config: EmailChannelConfig,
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
        cfg = self._config
        return cfg.enabled and bool(cfg.smtp_host and cfg.from_address and cfg.to_addresses)

    def _build_message(self, deals: list[SaleItem]) -> MIMEMultipart:
        message = MIMEMultipart("alternative")
        message["Subject"] = f"Uniqlo Sale Alert — {len(deals)} deal(s)"
        message["From"] = self._config.from_address
        message["To"] = ", ".join(self._config.to_addresses)
        body = _build_html(
            deals, self._server_url, self._low_stock_threshold,
            ignored_keywords=self._ignored_keywords,
        )
        message.attach(MIMEText(body, "html"))
        return message

    async def send(self, deals: list[SaleItem]) -> None:
        """Email *deals*; SMTP failures raise :class:`NotificationError` with a diagnosis."""
        if not deals:
            return

        cfg = self._config
        server = f"{cfg.smtp_host}:{cfg.smtp_port}"
        implicit_tls = cfg.use_tls and cfg.smtp_port == _IMPLICIT_TLS_PORT
        start_tls = cfg.use_tls and not implicit_tls
        logger.debug(
            "Sending %d deal(s) via %s (%s) to %s",
            len(deals), server,
            "implicit TLS" if implicit_tls else "STARTTLS" if start_tls else "plaintext",
            ", ".join(cfg.to_addresses),
        )

        try:
            await aiosmtplib.send(
                self._build_message(deals),
                hostname=cfg.smtp_host,
                port=cfg.smtp_port,
                use_tls=implicit_tls,
                start_tls=start_tls,
                username=cfg.smtp_user or None,
                password=cfg.smtp_password or None,
                timeout=_SMTP_TIMEOUT,
            )
        except aiosmtplib.SMTPAuthenticationError as exc:
            raise NotificationError(
                f"SMTP authentication failed for {cfg.smtp_user}@{server} — {exc}",
            ) from exc
        except aiosmtplib.SMTPRecipientsRefused as exc:
            raise NotificationError(f"All recipients refused by {server} — {exc}") from exc
        except aiosmtplib.SMTPResponseException as exc:
            raise NotificationError(
                f"SMTP server {server} returned error {exc.code}: {exc.message}",
            ) from exc
        except aiosmtplib.SMTPConnectError as exc:
            raise NotificationError(f"Cannot connect to SMTP server {server} — {exc}") from exc
        except (TimeoutError, aiosmtplib.SMTPTimeoutError) as exc:
            raise NotificationError(
                f"SMTP connection to {server} timed out after {_SMTP_TIMEOUT}s — {exc}",
            ) from exc
        except aiosmtplib.SMTPException as exc:
            raise NotificationError(f"SMTP error from {server} — {exc}") from exc
        logger.debug("Email sent to %s", cfg.to_addresses)
