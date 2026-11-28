"""Tests for the Runtime: check/reload/config-edit coordination and scheduling."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from uniqlo_sales_alerter.clients.uniqlo import UniqloClient
from uniqlo_sales_alerter.config import (
    AppConfig,
    IgnoredProduct,
    QuietHoursConfig,
    load_config,
    save_config,
)
from uniqlo_sales_alerter.models.products import SaleCheckResult, SaleItem, UniqloProduct
from uniqlo_sales_alerter.notifications.dispatcher import NotificationDispatcher
from uniqlo_sales_alerter.runtime import AppState, Runtime
from uniqlo_sales_alerter.services.sale_checker import SaleChecker
from uniqlo_sales_alerter.services.state import SeenVariantStore, StateSnapshot
from uniqlo_sales_alerter.services.stock import StockVerifier

from .conftest import IsolatedPaths, make_raw_product

RuntimeFactory = Callable[..., Runtime]

_PIPELINE_PRODUCT = "E100000-000"
_PIPELINE_CONFIG: dict[str, Any] = {"filters": {"gender": ["men"], "min_sale_percentage": 0}}


@pytest.fixture()
def make_runtime(isolated_paths: IsolatedPaths) -> RuntimeFactory:
    """Build a Runtime whose config lives in the per-test ``config.yaml``."""

    def _make(data: dict[str, Any] | None = None) -> Runtime:
        config = AppConfig.model_validate(data or {})
        save_config(config, isolated_paths.config_file)
        return Runtime(AppState.build(config), config_file=isolated_paths.config_file)

    return _make


@dataclass
class Pipeline:
    """Handles on the real check pipeline running against stubbed network calls."""

    dispatched: list[list[str]] = field(default_factory=list)
    fetch_started: asyncio.Event = field(default_factory=asyncio.Event)
    #: Cleared by a test to hold the sale-listing fetch until it is set again.
    release_fetch: asyncio.Event = field(default_factory=asyncio.Event)


@pytest.fixture()
def pipeline(monkeypatch: pytest.MonkeyPatch) -> Pipeline:
    """One matching product per check; dispatched batches are recorded, not sent."""
    handles = Pipeline()
    handles.release_fetch.set()
    product = UniqloProduct.model_validate(
        make_raw_product(product_id=_PIPELINE_PRODUCT, promo_price=10.0),
    )

    async def fetch_sale_products(self: UniqloClient) -> list[UniqloProduct]:
        handles.fetch_started.set()
        await handles.release_fetch.wait()
        return [product]

    async def passthrough(self: StockVerifier, items: list[SaleItem], **_: Any) -> list[SaleItem]:
        return items

    async def record(self: NotificationDispatcher, deals: list[SaleItem]) -> None:
        handles.dispatched.append([deal.product_id for deal in deals])

    monkeypatch.setattr(UniqloClient, "fetch_sale_products", fetch_sale_products)
    monkeypatch.setattr(UniqloClient, "fetch_products_by_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(StockVerifier, "verify", passthrough)
    monkeypatch.setattr(NotificationDispatcher, "dispatch", record)
    return handles


def _add_ignored(product_id: str):
    def mutate(current: AppConfig) -> AppConfig:
        updated = current.model_copy(deep=True)
        updated.filters.ignored_products.append(IgnoredProduct(id=product_id))
        return updated

    return mutate


class TestConfigEdits:
    async def test_concurrent_updates_are_not_lost(
        self,
        make_runtime: RuntimeFactory,
        isolated_paths: IsolatedPaths,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Two quick edits (e.g. two Ignore clicks) must both survive."""

        async def slow_enrich(config: AppConfig, client: UniqloClient) -> bool:
            await asyncio.sleep(0.01)  # a reload awaits the network here
            return False

        monkeypatch.setattr("uniqlo_sales_alerter.runtime.enrich_config", slow_enrich)
        runtime = make_runtime()

        await asyncio.gather(
            runtime.update_config(_add_ignored("E100000-000")),
            runtime.update_config(_add_ignored("E200000-000")),
        )

        expected = ["E100000-000", "E200000-000"]
        assert sorted(p.id for p in runtime.config.filters.ignored_products) == expected
        saved = load_config(isolated_paths.config_file, apply_env_overrides=False)
        assert sorted(p.id for p in saved.filters.ignored_products) == expected

    async def test_declined_mutation_changes_nothing(self, make_runtime: RuntimeFactory):
        runtime = make_runtime()
        state_before = runtime.state
        assert await runtime.update_config(lambda current: None) is None
        assert runtime.state is state_before

    async def test_failed_save_leaves_config_active(self, tmp_path: Path):
        config_dir = tmp_path / "config-as-directory"
        config_dir.mkdir()
        runtime = Runtime(AppState.build(AppConfig()), config_file=config_dir)

        with pytest.raises(OSError):
            await runtime.update_config(lambda current: current.model_copy(update={"port": 9000}))
        assert runtime.config.port == 8000


class TestCheckCoordination:
    async def test_checks_never_overlap(
        self, make_runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
    ):
        running = peak = 0

        async def fake_check(self: SaleChecker) -> SaleCheckResult:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            running -= 1
            return SaleCheckResult()

        monkeypatch.setattr(SaleChecker, "check", fake_check)
        runtime = make_runtime()

        await asyncio.gather(runtime.run_check(), runtime.run_check(), runtime.run_check())
        assert peak == 1

    async def test_reload_never_closes_the_session_of_a_running_check(
        self, make_runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
    ):
        started, release = asyncio.Event(), asyncio.Event()
        closed: list[SaleChecker] = []

        async def slow_check(self: SaleChecker) -> SaleCheckResult:
            started.set()
            await release.wait()
            return SaleCheckResult()

        async def record_close(self: SaleChecker) -> None:
            closed.append(self)

        monkeypatch.setattr(SaleChecker, "check", slow_check)
        monkeypatch.setattr(SaleChecker, "close", record_close)
        runtime = make_runtime()
        old_checker = runtime.state.sale_checker

        check = asyncio.create_task(runtime.run_check())
        await started.wait()
        await runtime.reload()

        assert runtime.state.sale_checker is not old_checker
        assert closed == [], "the running check still needs its HTTP session"
        release.set()
        await check
        assert closed == [old_checker]

    async def test_reload_closes_an_idle_checker_immediately(
        self, make_runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
    ):
        closed: list[SaleChecker] = []

        async def record_close(self: SaleChecker) -> None:
            closed.append(self)

        monkeypatch.setattr(SaleChecker, "close", record_close)
        runtime = make_runtime()
        old_checker = runtime.state.sale_checker

        await runtime.reload()
        assert closed == [old_checker]

    async def test_periodic_check_skipped_right_after_another_check(
        self, make_runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
    ):
        check = AsyncMock(return_value=SaleCheckResult())
        monkeypatch.setattr(SaleChecker, "check", check)
        runtime = make_runtime({"uniqlo": {"check_interval_minutes": 30}})

        await runtime.run_check()
        await runtime._periodic_check()
        assert check.await_count == 1

    async def test_periodic_check_skipped_during_quiet_hours(
        self, make_runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
    ):
        check = AsyncMock(return_value=SaleCheckResult())
        monkeypatch.setattr(SaleChecker, "check", check)
        monkeypatch.setattr(QuietHoursConfig, "is_active", lambda self, moment: True)
        runtime = make_runtime()

        await runtime._periodic_check()
        check.assert_not_awaited()


class TestAllThenNewCatchUp:
    async def test_catch_up_batch_is_sent_once_per_process_not_per_reload(
        self, make_runtime: RuntimeFactory, pipeline: Pipeline,
    ):
        runtime = make_runtime({**_PIPELINE_CONFIG, "notifications": {"notify_on": "all_then_new"}})

        await runtime.run_check()  # first check of the process: catch-up batch
        await runtime.reload()     # e.g. a Watch/Ignore click
        await runtime.run_check()  # nothing changed, so nothing is sent

        assert pipeline.dispatched == [[_PIPELINE_PRODUCT], []]

    @pytest.mark.parametrize("first_check_ends", ["after_the_reload", "during_the_reload"])
    async def test_reload_during_the_first_check_does_not_repeat_the_batch(
        self,
        make_runtime: RuntimeFactory,
        pipeline: Pipeline,
        monkeypatch: pytest.MonkeyPatch,
        first_check_ends: str,
    ):
        """Also when the batch goes out while the reload is still enriching metadata."""
        enrichment_started, release_enrichment = asyncio.Event(), asyncio.Event()

        async def slow_enrichment(config: AppConfig, client: UniqloClient) -> bool:
            enrichment_started.set()
            await release_enrichment.wait()
            return False

        monkeypatch.setattr("uniqlo_sales_alerter.runtime.enrich_config", slow_enrichment)
        runtime = make_runtime({**_PIPELINE_CONFIG, "notifications": {"notify_on": "all_then_new"}})
        pipeline.release_fetch.clear()

        first_check = asyncio.create_task(runtime.run_check())
        await pipeline.fetch_started.wait()
        reload = asyncio.create_task(runtime.reload())
        await enrichment_started.wait()
        if first_check_ends == "during_the_reload":
            pipeline.release_fetch.set()
            await first_check
            release_enrichment.set()
            await reload
        else:
            release_enrichment.set()
            await reload
            pipeline.release_fetch.set()
            await first_check
        await runtime.run_check()

        assert pipeline.dispatched == [[_PIPELINE_PRODUCT], []]


class TestStateMemoryAcrossReloads:
    async def test_state_kept_in_memory_survives_a_settings_save(
        self,
        make_runtime: RuntimeFactory,
        pipeline: Pipeline,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """An unwritable state file must not make every reload re-send the deals."""

        def unwritable(self: SeenVariantStore, snapshot: StateSnapshot) -> None:
            raise PermissionError("read-only volume")

        monkeypatch.setattr(SeenVariantStore, "save", unwritable)
        runtime = make_runtime({**_PIPELINE_CONFIG, "notifications": {"notify_on": "new_deals"}})

        await runtime.run_check()
        await runtime.reload()
        await runtime.run_check()

        assert pipeline.dispatched == [[_PIPELINE_PRODUCT], []]


class TestLifecycle:
    async def test_start_schedules_jobs_and_runs_the_startup_check_in_background(
        self, make_runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
    ):
        started = asyncio.Event()

        async def fake_check(self: SaleChecker) -> SaleCheckResult:
            started.set()
            return SaleCheckResult()

        monkeypatch.setattr(SaleChecker, "check", fake_check)
        runtime = make_runtime({
            "uniqlo": {"check_interval_minutes": 15, "scheduled_checks": ["8:00", "18:30"]},
        })

        runtime.start()
        try:
            assert sorted(job.id for job in runtime.scheduler.get_jobs()) == [
                "sale_check_08:00", "sale_check_18:30", "sale_check_interval",
            ]
            await asyncio.wait_for(started.wait(), timeout=5)
        finally:
            await runtime.shutdown()
        await asyncio.sleep(0)  # AsyncIOScheduler.shutdown() runs on the next loop tick
        assert not runtime.scheduler.running

    async def test_startup_check_can_be_disabled(
        self, make_runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
    ):
        check = AsyncMock(return_value=SaleCheckResult())
        monkeypatch.setattr(SaleChecker, "check", check)
        runtime = make_runtime({
            "uniqlo": {"check_interval_minutes": 0},
            "notifications": {"check_on_startup": False},
        })

        runtime.start()
        await asyncio.sleep(0)
        await runtime.shutdown()

        check.assert_not_awaited()
        assert runtime.scheduler.get_jobs() == []
