"""Notification dispatcher — routes alerts to all enabled channels."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, TypedDict

from uniqlo_sales_alerter.models.products import SaleItem
from uniqlo_sales_alerter.notifications.base import NotificationError, Notifier
from uniqlo_sales_alerter.notifications.console import ConsoleNotifier
from uniqlo_sales_alerter.notifications.email import EmailNotifier
from uniqlo_sales_alerter.notifications.html_report import HtmlReportNotifier
from uniqlo_sales_alerter.notifications.telegram import TelegramNotifier

if TYPE_CHECKING:
    from uniqlo_sales_alerter.config import AppConfig, EmailChannelConfig

logger = logging.getLogger(__name__)


class _ChannelOptions(TypedDict):
    """Rendering options shared by every notification channel."""

    server_url: str
    low_stock_threshold: int
    ignored_keywords: list[str]


def _email_config_problems(cfg: EmailChannelConfig) -> list[str]:
    """Reasons an *enabled* email channel cannot send."""
    checks = [
        (cfg.smtp_host, "smtp_host is empty"),
        (cfg.from_address, "from_address is empty"),
        (cfg.to_addresses, "to_addresses is empty"),
    ]
    return [message for value, message in checks if not value]


class NotificationDispatcher:
    """Creates notifiers from config and dispatches deals to all enabled channels.

    Channels send concurrently; a failure in one channel is logged and
    never prevents the others from sending.
    """

    def __init__(self, config: AppConfig) -> None:
        self._notifiers: list[Notifier] = self._build_notifiers(config)

    @staticmethod
    def _build_notifiers(config: AppConfig) -> list[Notifier]:
        notify_cfg = config.notifications
        channels = notify_cfg.channels
        shared: _ChannelOptions = {
            "server_url": config.full_server_url,
            "low_stock_threshold": notify_cfg.low_stock_threshold,
            "ignored_keywords": config.filters.ignored_keywords,
        }

        notifiers: list[Notifier] = [
            TelegramNotifier(channels.telegram, **shared),
            EmailNotifier(channels.email, **shared),
        ]
        if channels.email.enabled and (problems := _email_config_problems(channels.email)):
            logger.warning("Email is enabled but cannot send: %s", ", ".join(problems))
        if notify_cfg.preview_cli:
            notifiers.append(ConsoleNotifier(**shared))
        if notify_cfg.preview_html:
            notifiers.append(HtmlReportNotifier(**shared))

        for notifier in notifiers:
            logger.debug(
                "Registered %s (enabled=%s)", type(notifier).__name__, notifier.is_enabled(),
            )
        return notifiers

    def register(self, notifier: Notifier) -> None:
        """Register an additional notification channel at runtime."""
        self._notifiers.append(notifier)

    async def dispatch(self, deals: list[SaleItem]) -> None:
        """Send *deals* to every enabled notification channel."""
        if not deals:
            logger.debug("No deals to dispatch — skipping")
            return

        enabled = [notifier for notifier in self._notifiers if notifier.is_enabled()]
        logger.debug(
            "Dispatching %d deal(s) to %d of %d channel(s)",
            len(deals), len(enabled), len(self._notifiers),
        )
        await asyncio.gather(*(self._send(notifier, deals) for notifier in enabled))

    @staticmethod
    async def _send(notifier: Notifier, deals: list[SaleItem]) -> None:
        name = type(notifier).__name__
        try:
            await notifier.send(deals)
        except NotificationError as exc:
            logger.error("%s failed: %s", name, exc)
        except Exception:  # a broken channel must never take the others down
            logger.exception("Notification channel %s failed", name)
        else:
            logger.info("Sent %d deal(s) via %s", len(deals), name)
