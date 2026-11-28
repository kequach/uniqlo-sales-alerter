"""Tests for the FastAPI REST endpoints, browser actions, and settings page."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from uniqlo_sales_alerter import __version__
from uniqlo_sales_alerter.clients.uniqlo import UniqloClient
from uniqlo_sales_alerter.config import AppConfig, load_config, save_config
from uniqlo_sales_alerter.main import app
from uniqlo_sales_alerter.models.products import SaleCheckResult, SaleItem, UniqloProduct
from uniqlo_sales_alerter.notifications.dispatcher import NotificationDispatcher
from uniqlo_sales_alerter.runtime import AppState, Runtime
from uniqlo_sales_alerter.services.sale_checker import SaleChecker

from .conftest import IsolatedPaths, make_raw_product
from .conftest import sample_deal as _sample_deal

_WATCH_URL = (
    "https://www.uniqlo.com/de/de/products/E483045-000/00"
    "?colorDisplayCode=70&sizeDisplayCode=003"
)

ClientFactory = Callable[..., TestClient]


def _make_result(deals: list[SaleItem] | None = None) -> SaleCheckResult:
    deals = deals or [_sample_deal()]
    return SaleCheckResult(
        checked_at=datetime(2026, 4, 8, 12, 0, tzinfo=UTC),
        total_products_scanned=1000,
        total_on_sale=50,
        matching_deals=deals,
        new_deals=deals,
    )


@pytest.fixture()
def make_client(
    isolated_paths: IsolatedPaths, monkeypatch: pytest.MonkeyPatch,
) -> ClientFactory:
    """Build a TestClient whose config lives in the per-test ``config.yaml``.

    The lifespan is skipped (no scheduler, no startup check) and the Uniqlo
    lookups used for name resolution and reload enrichment are stubbed, so
    tests exercise the real save → reload → serve path without the network.
    """
    monkeypatch.setattr(UniqloClient, "fetch_products_by_ids", AsyncMock(return_value=[]))
    monkeypatch.setattr(UniqloClient, "fetch_product_l2s", AsyncMock(return_value=[]))

    def _make(
        data: dict[str, Any] | None = None,
        *,
        last_result: SaleCheckResult | None = None,
    ) -> TestClient:
        config = AppConfig.model_validate(data or {})
        save_config(config, isolated_paths.config_file)
        checker = SaleChecker(config, state_file=isolated_paths.state_file)
        checker.last_result = last_result
        app.state.runtime = Runtime(AppState(
            config=config,
            sale_checker=checker,
            dispatcher=NotificationDispatcher(config),
        ))
        app.router.lifespan_context = None  # type: ignore[assignment]
        return TestClient(app)

    return _make


@pytest.fixture()
def client(make_client: ClientFactory) -> TestClient:
    """A client with default config and one cached sale-check result."""
    return make_client(last_result=_make_result())


def _saved_config(paths: IsolatedPaths) -> AppConfig:
    return load_config(paths.config_file, apply_env_overrides=False)


def _set_last_result(deals: list[SaleItem]) -> None:
    app.state.runtime.state.sale_checker.last_result = _make_result(deals)


class TestHealthEndpoint:
    def test_health(self, client: TestClient):
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


class TestSalesEndpoint:
    def test_get_sales(self, client: TestClient):
        resp = client.get("/api/v1/sales")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_products_scanned"] == 1000
        assert len(data["matching_deals"]) == 1
        assert data["matching_deals"][0]["product_id"] == "E123456-000"

    def test_returns_503_when_no_result(self, make_client: ClientFactory):
        resp = make_client().get("/api/v1/sales")
        assert resp.status_code == 503

    def test_filter_by_gender(self, client: TestClient):
        _set_last_result([
            _sample_deal(product_id="E001", gender="MEN"),
            _sample_deal(product_id="E002", gender="WOMEN"),
        ])
        data = client.get("/api/v1/sales?gender=women").json()
        assert [deal["product_id"] for deal in data["matching_deals"]] == ["E002"]

    def test_filter_by_min_discount(self, client: TestClient):
        _set_last_result([
            _sample_deal(product_id="E001", discount_percentage=60),
            _sample_deal(product_id="E002", discount_percentage=30),
        ])
        data = client.get("/api/v1/sales?min_discount=50").json()
        assert [deal["product_id"] for deal in data["matching_deals"]] == ["E001"]


class TestProductEndpoint:
    def test_get_existing_product(self, client: TestClient):
        resp = client.get("/api/v1/products/E123456-000")
        assert resp.status_code == 200
        assert resp.json()["name"] == "Test T-Shirt"

    def test_product_not_found(self, client: TestClient):
        resp = client.get("/api/v1/products/ENOTFOUND")
        assert resp.status_code == 404


class TestVerifyProduct:
    def test_returns_name_for_known_product(
        self, make_client: ClientFactory, monkeypatch: pytest.MonkeyPatch,
    ):
        client = make_client()
        product = UniqloProduct.model_validate(
            make_raw_product(product_id="E100000-000", name="Shirt"),
        )
        monkeypatch.setattr(
            UniqloClient, "fetch_products_by_ids", AsyncMock(return_value=[product]),
        )
        resp = client.get("/api/v1/products/E100000-000/verify")
        assert resp.status_code == 200
        assert resp.json() == {"product_id": "E100000-000", "name": "Shirt"}

    def test_unknown_product_returns_404(self, make_client: ClientFactory):
        resp = make_client().get("/api/v1/products/E999999-000/verify")
        assert resp.status_code == 404


class TestTriggerCheck:
    def test_trigger_check(self, client: TestClient):
        result = _make_result()
        with patch.object(
            app.state.runtime.state.sale_checker,
            "check", new_callable=AsyncMock, return_value=result,
        ):
            resp = client.post("/api/v1/sales/check")
        assert resp.status_code == 200
        assert resp.json()["total_products_scanned"] == 1000

    def test_unreadable_state_file_is_reported_as_503(
        self,
        make_client: ClientFactory,
        isolated_paths: IsolatedPaths,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(UniqloClient, "fetch_sale_products", AsyncMock(return_value=[]))
        isolated_paths.state_file.mkdir()  # exists, but can't be read as a file

        resp = make_client().post("/api/v1/sales/check")

        assert resp.status_code == 503
        assert "Cannot read state file" in resp.json()["detail"]


class TestConfigEndpoint:
    _SECRETS = {
        "notifications": {
            "channels": {
                "telegram": {"enabled": True, "bot_token": "secret-token", "chat_id": "123"},
                "email": {"enabled": True, "smtp_password": "secret-pw"},
            },
        },
    }

    def test_get_config_redacts_secrets(self, make_client: ClientFactory):
        data = make_client(self._SECRETS).get("/api/v1/config").json()
        channels = data["notifications"]["channels"]
        assert channels["telegram"]["bot_token"] == "***"
        assert channels["email"]["smtp_password"] == "***"

    def test_put_persists_and_reloads(
        self, make_client: ClientFactory, isolated_paths: IsolatedPaths,
    ):
        client = make_client()
        body = client.get("/api/v1/config").json()
        body["filters"]["min_sale_percentage"] = 35

        resp = client.put("/api/v1/config", json=body)

        assert resp.status_code == 200
        assert resp.json()["config"]["filters"]["min_sale_percentage"] == 35
        assert client.get("/api/v1/config").json()["filters"]["min_sale_percentage"] == 35
        assert _saved_config(isolated_paths).filters.min_sale_percentage == 35

    def test_put_keeps_redacted_secrets(
        self, make_client: ClientFactory, isolated_paths: IsolatedPaths,
    ):
        client = make_client(self._SECRETS)
        body = client.get("/api/v1/config").json()
        body["filters"]["min_sale_percentage"] = 20

        resp = client.put("/api/v1/config", json=body)

        assert resp.status_code == 200
        assert resp.json()["config"]["notifications"]["channels"]["telegram"]["bot_token"] == "***"
        saved = _saved_config(isolated_paths).notifications.channels
        assert saved.telegram.bot_token == "secret-token"
        assert saved.email.smtp_password == "secret-pw"

    def test_put_rejects_invalid_config(
        self, make_client: ClientFactory, isolated_paths: IsolatedPaths,
    ):
        client = make_client()
        before = isolated_paths.config_file.read_text(encoding="utf-8")
        body = client.get("/api/v1/config").json()
        body["filters"]["min_sale_percentage"] = 150

        resp = client.put("/api/v1/config", json=body)

        assert resp.status_code == 400
        assert isolated_paths.config_file.read_text(encoding="utf-8") == before

    def test_put_reports_unwritable_config_as_json_error(
        self, make_client: ClientFactory, isolated_paths: IsolatedPaths,
    ):
        client = make_client()
        isolated_paths.config_file.unlink()
        isolated_paths.config_file.mkdir()  # writing to a directory raises OSError
        body = client.get("/api/v1/config").json()
        body["filters"]["min_sale_percentage"] = 10

        resp = client.put("/api/v1/config", json=body)

        assert resp.status_code == 500
        assert "Could not save the configuration" in resp.json()["detail"]
        assert client.get("/api/v1/config").json()["filters"]["min_sale_percentage"] == 50


class TestIgnoreAction:
    def test_adds_product_and_persists(
        self, make_client: ClientFactory, isolated_paths: IsolatedPaths,
    ):
        resp = make_client().get("/actions/ignore/E100000-000", params={"name": "Shirt"})
        assert resp.status_code == 200
        assert "added to your ignore list" in resp.text
        saved = _saved_config(isolated_paths).filters.ignored_products
        assert [(entry.id, entry.name) for entry in saved] == [("E100000-000", "Shirt")]

    def test_already_ignored_is_case_insensitive(self, make_client: ClientFactory):
        client = make_client(
            {"filters": {"ignored_products": [{"id": "E100000-000", "name": "Shirt"}]}},
        )
        assert "Already ignored" in client.get("/actions/ignore/e100000-000").text

    def test_unknown_product_is_not_added(
        self, make_client: ClientFactory, isolated_paths: IsolatedPaths,
    ):
        resp = make_client().get("/actions/ignore/E999999-000")
        assert "Product not found" in resp.text
        assert _saved_config(isolated_paths).filters.ignored_products == []

    def test_confirmation_page_escapes_name(self, make_client: ClientFactory):
        resp = make_client().get(
            "/actions/ignore/E100000-000", params={"name": "<script>alert(1)</script>"},
        )
        assert "<script>alert(1)</script>" not in resp.text
        assert "&lt;script&gt;" in resp.text


class TestWatchAction:
    def test_adds_variant_from_url(
        self, make_client: ClientFactory, isolated_paths: IsolatedPaths,
    ):
        resp = make_client().get(
            "/actions/watch/E483045-000", params={"name": "Satin Rock", "url": _WATCH_URL},
        )
        assert resp.status_code == 200
        assert "added to your watch list" in resp.text
        variants = _saved_config(isolated_paths).filters.watched_variants
        assert [(v.id, v.color, v.size, v.name) for v in variants] == [
            ("E483045-000", "70", "003", "Satin Rock"),
        ]

    def test_uses_path_product_id_when_url_is_not_a_product_page(
        self, make_client: ClientFactory, isolated_paths: IsolatedPaths,
    ):
        """An ID-less entry would match every product, so the path ID is always used."""
        make_client().get(
            "/actions/watch/E483045-000",
            params={"name": "Satin Rock", "url": "https://www.uniqlo.com/de/de/feature/sale"},
        )
        variants = _saved_config(isolated_paths).filters.watched_variants
        assert [variant.id for variant in variants] == ["E483045-000"]

    def test_already_watched_variant(self, make_client: ClientFactory):
        client = make_client(
            {"filters": {"watched_variants": [{"url": _WATCH_URL, "name": "Satin Rock"}]}},
        )
        resp = client.get(
            "/actions/watch/E483045-000", params={"name": "Satin Rock", "url": _WATCH_URL},
        )
        assert "Already watched" in resp.text


class TestUnwatchAction:
    """The /actions/unwatch endpoint should filter by color+size when provided."""

    _VARIANTS = [
        {"id": "E001", "color": "09", "size": "002", "name": "Black M"},
        {"id": "E001", "color": "01", "size": "003", "name": "White L"},
        {"id": "E002", "color": "05", "size": "001", "name": "Other"},
    ]

    def test_with_color_and_size_removes_only_matching(
        self, make_client: ClientFactory, isolated_paths: IsolatedPaths,
    ):
        client = make_client({"filters": {"watched_variants": self._VARIANTS}})
        resp = client.get("/actions/unwatch/E001?name=Test&color=09&size=002")
        assert resp.status_code == 200
        assert "removed" in resp.text.lower()
        remaining = _saved_config(isolated_paths).filters.watched_variants
        assert [(v.id, v.color, v.size) for v in remaining] == [
            ("E001", "01", "003"), ("E002", "05", "001"),
        ]

    def test_without_color_removes_all_for_product(
        self, make_client: ClientFactory, isolated_paths: IsolatedPaths,
    ):
        client = make_client({"filters": {"watched_variants": self._VARIANTS}})
        assert client.get("/actions/unwatch/E001?name=Test").status_code == 200
        remaining = _saved_config(isolated_paths).filters.watched_variants
        assert [v.id for v in remaining] == ["E002"]

    def test_nonexistent_variant_returns_not_watched(
        self, make_client: ClientFactory, isolated_paths: IsolatedPaths,
    ):
        client = make_client({"filters": {"watched_variants": self._VARIANTS[:1]}})
        resp = client.get("/actions/unwatch/E001?name=Test&color=99&size=999")
        assert resp.status_code == 200
        assert "not on your watch list" in resp.text
        assert len(_saved_config(isolated_paths).filters.watched_variants) == 1


class TestSettingsPage:
    def test_renders_with_secrets_redacted(self, make_client: ClientFactory):
        resp = make_client(TestConfigEndpoint._SECRETS).get("/settings")
        assert resp.status_code == 200
        assert "secret-token" not in resp.text
        assert "secret-pw" not in resp.text
        assert f"v{__version__}" in resp.text

    def test_config_json_cannot_close_the_script_tag(self, make_client: ClientFactory):
        payload = "</script><img src=x onerror=alert(1)>"
        client = make_client({"filters": {"ignored_keywords": [payload]}})
        assert payload not in client.get("/settings").text

    def test_lists_storefronts_grouped_by_support_level(self, make_client: ClientFactory):
        page = make_client({"uniqlo": {"country": "th/en"}}).get("/settings").text
        assert '<option value="th/en">Thailand (th/en)</option>' in page
        full = page.index('<optgroup label="Full Support">')
        limited = page.index('<optgroup label="Limited Support (no discount %)">')
        assert full < page.index('value="ph/en"') < limited < page.index('value="sg/en"')
