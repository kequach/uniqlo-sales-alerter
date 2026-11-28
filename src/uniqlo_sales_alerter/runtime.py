"""Application runtime: owns the active configuration and serialises work on it.

A :class:`Runtime` holds the current :class:`AppState` (config, sale checker,
notification dispatcher), the APScheduler instance, and two locks:

- the **check lock** runs one sale check at a time — checks share the state
  file and, within a config generation, the HTTP session;
- the **config lock** turns config edits and reloads into atomic
  read-modify-write operations, so two quick clicks on notification action
  links can't overwrite each other.

A reload swaps in a freshly built :class:`AppState`.  The previous checker's
HTTP session is closed only once no check is using it any more.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from uniqlo_sales_alerter.config import AppConfig, load_config, save_config
from uniqlo_sales_alerter.models.products import SaleCheckResult
from uniqlo_sales_alerter.notifications.dispatcher import NotificationDispatcher
from uniqlo_sales_alerter.services.enrichment import enrich_config
from uniqlo_sales_alerter.services.sale_checker import SaleChecker

logger = logging.getLogger(__name__)

#: A periodic check is skipped when another check finished within this
#: fraction of the interval (e.g. a fixed-time check just ran).
_RECENT_CHECK_FRACTION = 0.8
_INTERVAL_JOB_ID = "sale_check_interval"

#: Derives an updated config from the active one, or returns ``None`` to
#: leave everything unchanged.
ConfigMutation = Callable[[AppConfig], AppConfig | None]


@dataclass(frozen=True)
class AppState:
    """Everything built from one configuration generation."""

    config: AppConfig
    sale_checker: SaleChecker
    dispatcher: NotificationDispatcher

    @classmethod
    def build(cls, config: AppConfig, *, catch_up: bool = True) -> AppState:
        """Create the sale checker and dispatcher for *config*."""
        return cls(
            config=config,
            sale_checker=SaleChecker(config, catch_up=catch_up),
            dispatcher=NotificationDispatcher(config),
        )


class Runtime:
    """Owns the active :class:`AppState` and coordinates checks and config changes."""

    def __init__(
        self,
        state: AppState,
        *,
        config_file: Path | None = None,
        scheduler: AsyncIOScheduler | None = None,
    ) -> None:
        self._state = state
        self._config_file = config_file
        self.scheduler = scheduler or AsyncIOScheduler()
        self.last_check_at: datetime | None = None
        self._check_lock = asyncio.Lock()
        self._config_lock = asyncio.Lock()
        self._retired_checkers: list[SaleChecker] = []
        self._startup_check: asyncio.Task[None] | None = None

    @classmethod
    async def create(cls, config: AppConfig, *, config_file: Path | None = None) -> Runtime:
        """Build a runtime for *config*, enriching watched/ignored metadata first."""
        runtime = cls(AppState.build(config), config_file=config_file)
        await runtime._enrich(runtime.state)
        return runtime

    @property
    def state(self) -> AppState:
        """The active configuration generation."""
        return self._state

    @property
    def config(self) -> AppConfig:
        """The active configuration."""
        return self._state.config

    @property
    def last_result(self) -> SaleCheckResult | None:
        """Result of the most recent check of the active generation."""
        return self._state.sale_checker.last_result

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Register the check jobs, start the scheduler and kick off the startup check.

        The startup check runs in the background so the web UI is reachable
        right away instead of only after the first (possibly long) check.
        """
        self.schedule_checks()
        self.scheduler.start()
        if self.config.notifications.check_on_startup:
            self._startup_check = asyncio.create_task(
                _run_logged(self.run_check, "Initial sale check failed — will retry on schedule"),
            )
        else:
            logger.info("Startup check disabled (check_on_startup=false)")

    async def shutdown(self) -> None:
        """Stop the scheduler, cancel the startup check and close HTTP sessions."""
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        if self._startup_check is not None and not self._startup_check.done():
            self._startup_check.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._startup_check
        await self._close_retired()
        await self._state.sale_checker.close()

    def schedule_checks(self) -> None:
        """(Re)register the periodic and fixed-time check jobs for the active config."""
        self.scheduler.remove_all_jobs()
        uniqlo = self.config.uniqlo

        if uniqlo.check_interval_minutes > 0:
            self.scheduler.add_job(
                self._periodic_job, "interval",
                minutes=uniqlo.check_interval_minutes, id=_INTERVAL_JOB_ID,
            )
            logger.info(
                "Scheduled periodic checks every %d minute(s)", uniqlo.check_interval_minutes,
            )
        else:
            logger.info("Periodic checks disabled (check_interval_minutes=0)")

        for check_time in uniqlo.scheduled_checks:
            hour, minute = map(int, check_time.split(":"))
            self.scheduler.add_job(
                self._scheduled_job, "cron",
                hour=hour, minute=minute, id=f"sale_check_{check_time}",
            )
            logger.info("Scheduled fixed check at %s", check_time)

    # ------------------------------------------------------------------
    # Sale checks
    # ------------------------------------------------------------------

    async def run_check(self) -> SaleCheckResult:
        """Run a sale check now and dispatch its notifications."""
        async with self._check_lock:
            state, result = await self._check_locked()
        await self._dispatch(state, result)
        return result

    async def _periodic_check(self) -> None:
        """Interval check: skipped during quiet hours or right after another check."""
        config = self.config
        if config.quiet_hours.is_active(datetime.now().time()):
            logger.debug(
                "Quiet hours active (%s – %s) — skipping periodic check",
                config.quiet_hours.start, config.quiet_hours.end,
            )
            return
        async with self._check_lock:
            # Decided under the lock, so a fixed-time check that was still
            # running when the interval fired counts as "recent".
            interval = timedelta(minutes=config.uniqlo.check_interval_minutes)
            if self._checked_within(interval * _RECENT_CHECK_FRACTION):
                logger.debug("Skipping periodic check — another check ran recently")
                return
            state, result = await self._check_locked()
        await self._dispatch(state, result)

    async def _periodic_job(self) -> None:
        await _run_logged(self._periodic_check, "Periodic sale check failed")

    async def _scheduled_job(self) -> None:
        await _run_logged(self.run_check, "Scheduled sale check failed")

    def _checked_within(self, window: timedelta) -> bool:
        return self.last_check_at is not None and datetime.now() - self.last_check_at < window

    async def _check_locked(self) -> tuple[AppState, SaleCheckResult]:
        """Run the active checker's check; the caller holds the check lock."""
        state = self._state
        try:
            result = await state.sale_checker.check()
        finally:
            await self._close_retired()
        self.last_check_at = datetime.now()
        if not state.sale_checker.catch_up_pending:
            # A reload during this check handed the then-pending catch-up
            # flag to the new checker, but the batch has gone out now.
            self._state.sale_checker.catch_up_pending = False
        logger.info(
            "Sale check complete — %d matching deals (%d new)",
            len(result.matching_deals), len(result.new_deals),
        )
        return state, result

    @staticmethod
    async def _dispatch(state: AppState, result: SaleCheckResult) -> None:
        notify_on = state.config.notifications.notify_on
        deals = result.matching_deals if notify_on == "every_check" else result.new_deals
        await state.dispatcher.dispatch(deals)

    # ------------------------------------------------------------------
    # Configuration changes
    # ------------------------------------------------------------------

    async def reload(self) -> AppConfig:
        """Re-read the config file (without env overrides) and activate it."""
        async with self._config_lock:
            config = load_config(self._config_file, apply_env_overrides=False)
            await self._activate(config)
            return config

    async def update_config(self, mutate: ConfigMutation) -> AppConfig | None:
        """Atomically derive a new config from the active one, save and activate it.

        *mutate* runs under the config lock against the latest config.  The
        saved file is read back before activation so the YAML stays the
        single source of truth (``${VAR}`` placeholders included).  Returns
        the activated config, or ``None`` when *mutate* declined the change.

        Raises :class:`OSError` when the file cannot be written; nothing
        changes in that case.
        """
        async with self._config_lock:
            updated = mutate(self.config)
            if updated is None:
                return None
            save_config(updated, self._config_file)
            config = load_config(self._config_file, apply_env_overrides=False)
            await self._activate(config)
            return config

    async def _activate(self, config: AppConfig) -> None:
        """Swap in a generation built from *config*; the caller holds the config lock."""
        previous = self._state
        state = AppState.build(config, catch_up=previous.sale_checker.catch_up_pending)
        await self._enrich(state)
        self._state = state
        self.schedule_checks()
        await self._retire(previous.sale_checker)
        logger.info("Config reloaded")

    async def _enrich(self, state: AppState) -> None:
        """Fill in watched/ignored metadata, persisting the config when it changed."""
        try:
            changed = await enrich_config(state.config, state.sale_checker.http_client)
        except Exception as exc:  # best effort: never block startup or a reload
            logger.warning("Watched-variant enrichment failed (%s) — will retry on reload", exc)
            return
        if changed:
            try:
                save_config(state.config, self._config_file)
            except OSError as exc:
                logger.warning("Could not save enriched metadata: %s", exc)

    async def _retire(self, checker: SaleChecker) -> None:
        """Close *checker* now, or after the running check if one is in flight."""
        if self._check_lock.locked():
            self._retired_checkers.append(checker)
        else:
            await checker.close()

    async def _close_retired(self) -> None:
        retired, self._retired_checkers = self._retired_checkers, []
        for checker in retired:
            await checker.close()


async def _run_logged(job: Callable[[], Awaitable[object]], failure_message: str) -> None:
    """Run a background *job*, logging instead of raising its failure.

    Scheduler jobs and the startup task have no caller to report to; an
    exception would otherwise only surface as an unhandled-task warning.
    """
    try:
        await job()
    except Exception:
        logger.exception(failure_message)
