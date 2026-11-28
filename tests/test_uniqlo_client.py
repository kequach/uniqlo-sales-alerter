"""Tests for the Uniqlo API client with mocked HTTP responses."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from uniqlo_sales_alerter.clients.uniqlo import (
    UniqloClient,
    _backoff_seconds,
    _retry_after,
)
from uniqlo_sales_alerter.config import AppConfig
from uniqlo_sales_alerter.models.products import UniqloApiResponse

from .conftest import make_api_response, make_raw_product
from .curl_mock import FakeResponse, curl_mock


@pytest.fixture()
def config() -> AppConfig:
    return AppConfig.model_validate({"uniqlo": {"country": "de/de"}})


@pytest.fixture()
async def client(config: AppConfig):
    c = UniqloClient(config)
    yield c
    await c.aclose()


class TestFetchSaleProducts:
    """Tests for merging the per-country sale listing sources."""

    @pytest.mark.asyncio
    @curl_mock
    async def test_fetch_sale_products(self, client: UniqloClient, config: AppConfig):
        products = [
            make_raw_product(product_id=f"E{i:06d}-000", promo_price=10.0)
            for i in range(3)
        ]
        response = make_api_response(products, total=3)
        route = curl_mock.get(config.base_url).mock(
            return_value=FakeResponse(200, json=response),
        )

        result = await client.fetch_sale_products()
        assert len(result) == 3
        assert result[0].product_id == "E000000-000"
        assert route.call_count == 1, "de/de only queries the discount flag"
        assert client.failed_listing_pages == 0

    @pytest.mark.asyncio
    @curl_mock
    async def test_merges_discount_and_limited_offer(self):
        """Country with both v5_disc and v5_ltd merges results."""
        cfg = AppConfig.model_validate({"uniqlo": {"country": "id/en"}})
        c = UniqloClient(cfg)
        discount_products = [make_raw_product(product_id="E001", promo_price=10.0)]
        limited_products = [make_raw_product(product_id="E002", promo_price=15.0)]
        discount_resp = make_api_response(discount_products, total=1)
        limited_resp = make_api_response(limited_products, total=1)
        curl_mock.get(cfg.base_url).side_effect = [
            FakeResponse(200, json=discount_resp),
            FakeResponse(200, json=limited_resp),
        ]

        result = await c.fetch_sale_products()
        pids = {p.product_id for p in result}
        assert pids == {"E001", "E002"}
        await c.aclose()

    @pytest.mark.asyncio
    @curl_mock
    async def test_deduplicates_across_flags(self):
        cfg = AppConfig.model_validate({"uniqlo": {"country": "id/en"}})
        c = UniqloClient(cfg)
        same_product = make_raw_product(product_id="E001", promo_price=10.0)
        route = curl_mock.get(cfg.base_url).mock(
            return_value=FakeResponse(200, json=make_api_response([same_product], total=1)),
        )

        result = await c.fetch_sale_products()
        assert route.call_count == 2
        assert len(result) == 1
        await c.aclose()

    @pytest.mark.asyncio
    @curl_mock
    @pytest.mark.parametrize("country", ["id/en", "ph/en", "th/en", "us/en"])
    async def test_sends_discount_and_limited_offer_flags(self, country: str):
        """Countries with v5_disc+v5_ltd (incl. PH/TH since 1.7) query both flagCodes."""
        cfg = AppConfig.model_validate({"uniqlo": {"country": country}})
        c = UniqloClient(cfg)
        response = make_api_response([], total=0)
        v5_route = curl_mock.get(cfg.base_url).mock(
            return_value=FakeResponse(200, json=response)
        )

        await c.fetch_sale_products()

        v5_urls = [str(call.request.url) for call in v5_route.calls]
        assert sorted(u.split("flagCodes=")[1].split("&")[0] for u in v5_urls) == [
            "discount", "limitedOffer",
        ]
        assert all("/api/commerce/v5/" in u for u in v5_urls)
        await c.aclose()


class TestSalePathsFetching:
    """Tests for sale_paths-based product fetching (e.g. Singapore)."""

    @pytest.mark.asyncio
    @curl_mock
    async def test_sale_paths_adds_products(self):
        """Products from sale_paths are merged with flagCode results."""
        cfg = AppConfig.model_validate({
            "uniqlo": {"country": "sg/en", "sale_paths": ["5856"]},
        })
        client = UniqloClient(cfg)

        flag_product = make_raw_product(product_id="E001", promo_price=10.0)
        flag_resp = make_api_response([flag_product], total=1)
        path_product = make_raw_product(product_id="E002")
        path_resp = make_api_response([path_product], total=1)

        curl_mock.get(cfg.base_url).side_effect = [
            FakeResponse(200, json=flag_resp),   # v5_disc
            FakeResponse(200, json=path_resp),   # path=5856
        ]

        result = await client.fetch_sale_products()
        pids = {p.product_id for p in result}
        assert pids == {"E001", "E002"}
        await client.aclose()

    @pytest.mark.asyncio
    @curl_mock
    async def test_sale_paths_deduplicates(self):
        """Same product from flagCodes and sale_paths is not duplicated."""
        cfg = AppConfig.model_validate({
            "uniqlo": {"country": "sg/en", "sale_paths": ["5856"]},
        })
        client = UniqloClient(cfg)

        product = make_raw_product(product_id="E001", promo_price=10.0)
        resp = make_api_response([product], total=1)

        curl_mock.get(cfg.base_url).side_effect = [
            FakeResponse(200, json=resp),   # v5_disc
            FakeResponse(200, json=resp),   # path=5856
        ]

        result = await client.fetch_sale_products()
        assert len(result) == 1
        await client.aclose()

    @pytest.mark.asyncio
    @curl_mock
    async def test_empty_sale_paths_no_extra_requests(
        self, client: UniqloClient, config: AppConfig,
    ):
        """When sale_paths is empty, no extra API calls are made."""
        empty = make_api_response([], total=0)
        v5_route = curl_mock.get(config.base_url).mock(
            return_value=FakeResponse(200, json=empty),
        )

        await client.fetch_sale_products()

        v5_urls = [str(call.request.url) for call in v5_route.calls]
        assert not any("path=" in u for u in v5_urls)

    @pytest.mark.asyncio
    @curl_mock
    async def test_multiple_sale_paths(self):
        """Multiple sale_paths each get their own request."""
        cfg = AppConfig.model_validate({
            "uniqlo": {"country": "sg/en", "sale_paths": ["5856", "5857"]},
        })
        client = UniqloClient(cfg)

        p1 = make_raw_product(product_id="E001")
        p2 = make_raw_product(product_id="E002")
        empty = make_api_response([], total=0)

        curl_mock.get(cfg.base_url).side_effect = [
            FakeResponse(200, json=empty),                    # v5_disc
            FakeResponse(200, json=make_api_response([p1])),  # path=5856
            FakeResponse(200, json=make_api_response([p2])),  # path=5857
        ]

        result = await client.fetch_sale_products()
        pids = {p.product_id for p in result}
        assert pids == {"E001", "E002"}
        await client.aclose()


class TestPagination:
    @pytest.mark.asyncio
    @curl_mock
    async def test_fetch_single_page(
        self, client: UniqloClient, config: AppConfig
    ):
        products = [
            make_raw_product(product_id=f"E{i:06d}-000") for i in range(3)
        ]
        response = make_api_response(products, total=3)
        route = curl_mock.get(config.base_url).mock(
            return_value=FakeResponse(200, json=response)
        )

        result = await client.fetch_sale_products()
        assert len(result) == 3
        assert result[0].product_id == "E000000-000"
        assert route.call_count == 1

    @pytest.mark.asyncio
    @curl_mock
    async def test_fetch_with_pagination(
        self, client: UniqloClient, config: AppConfig
    ):
        page1 = [
            make_raw_product(product_id=f"E{i:06d}-000") for i in range(100)
        ]
        page2 = [
            make_raw_product(product_id=f"E{i:06d}-000")
            for i in range(100, 130)
        ]

        page1_resp = make_api_response(page1, total=130)
        page1_resp["result"]["pagination"]["count"] = 100
        page2_resp = make_api_response(page2, total=130)
        page2_resp["result"]["pagination"]["offset"] = 100
        page2_resp["result"]["pagination"]["count"] = 30

        route = curl_mock.get(config.base_url)
        route.side_effect = [
            FakeResponse(200, json=page1_resp),
            FakeResponse(200, json=page2_resp),
        ]

        result = await client.fetch_sale_products()
        assert len(result) == 130
        assert route.call_count == 2

    @pytest.mark.asyncio
    async def test_remaining_pages_fetched_after_first_and_failures_skipped(
        self, client: UniqloClient,
    ):
        """Page 1 reveals the total; later pages are fetched and a failed one is skipped."""

        def page(start: int, stop: int) -> UniqloApiResponse:
            products = [make_raw_product(product_id=f"E{i:06d}-000") for i in range(start, stop)]
            return UniqloApiResponse.model_validate(make_api_response(products, total=250))

        pages = {0: page(0, 100), 100: None, 200: page(200, 250)}
        requested: list[int] = []

        async def fake_fetch_page(offset: int, extra_params=None):
            requested.append(offset)
            return pages[offset]

        with patch.object(client, "_fetch_page", side_effect=fake_fetch_page):
            result = await client.fetch_products_by_ids(["E000000-000"])

        assert requested[0] == 0, "the first page must be fetched before the others"
        assert sorted(requested) == [0, 100, 200]
        assert len(result) == 150
        assert result[-1].product_id == "E000249-000"


class TestErrorHandling:
    @pytest.mark.asyncio
    @curl_mock
    async def test_handles_api_error_status(
        self, client: UniqloClient, config: AppConfig
    ):
        error_resp = {
            "status": "nok",
            "error": {"code": 0, "details": [{"message": "error"}]},
        }
        curl_mock.get(config.base_url).mock(
            return_value=FakeResponse(200, json=error_resp)
        )

        result = await client.fetch_sale_products()
        assert result == []
        assert client.failed_listing_pages == 1

    @pytest.mark.asyncio
    @curl_mock
    async def test_handles_http_500(
        self, client: UniqloClient, config: AppConfig
    ):
        route = curl_mock.get(config.base_url).mock(return_value=FakeResponse(500))

        with patch("uniqlo_sales_alerter.clients.uniqlo.asyncio.sleep"):
            result = await client.fetch_sale_products()
        assert result == []
        assert route.call_count == 3, "a 5xx page is retried MAX_RETRIES times"
        assert client.failed_listing_pages == 1, "counted once, after the retries"

    @pytest.mark.asyncio
    @curl_mock
    async def test_sends_correct_headers(
        self, client: UniqloClient, config: AppConfig
    ):
        response = make_api_response([], total=0)
        route = curl_mock.get(config.base_url).mock(
            return_value=FakeResponse(200, json=response)
        )

        await client.fetch_sale_products()

        assert route.called
        request = route.calls[0].request
        assert request.headers["x-fr-clientid"] == "uq.de.web-spa"
        assert request.headers["accept"] == "application/json"


class TestFetchProductL2s:
    @pytest.mark.asyncio
    @curl_mock
    async def test_returns_l2_variants(
        self, client: UniqloClient, config: AppConfig,
    ):
        l2_data = [
            {"l2Id": "abc", "color": {"displayCode": "01"}, "size": {"name": "M"}},
        ]
        url = f"{config.base_url}/E123-000/price-groups/00"
        curl_mock.get(url).mock(
            return_value=FakeResponse(200, json={"result": {"l2s": l2_data}}),
        )

        result = await client.fetch_product_l2s("E123-000", "00")
        assert len(result) == 1
        assert result[0]["l2Id"] == "abc"

    @pytest.mark.asyncio
    @curl_mock
    async def test_returns_empty_on_http_error(
        self, client: UniqloClient, config: AppConfig,
    ):
        url = f"{config.base_url}/E123-000/price-groups/00"
        curl_mock.get(url).mock(return_value=FakeResponse(500))

        with patch("uniqlo_sales_alerter.clients.uniqlo.asyncio.sleep"):
            result = await client.fetch_product_l2s("E123-000", "00")
        assert result == []


class TestFetchVariantStock:
    @pytest.mark.asyncio
    @curl_mock
    async def test_returns_stock_map(
        self, client: UniqloClient, config: AppConfig,
    ):
        stock_data = {"abc": {"statusCode": "IN_STOCK", "quantity": 5}}
        url = f"{config.base_url}/E123-000/price-groups/00/stock"
        curl_mock.get(url).mock(
            return_value=FakeResponse(200, json={"result": stock_data}),
        )

        result = await client.fetch_variant_stock("E123-000", "00")
        assert result["abc"]["statusCode"] == "IN_STOCK"

    @pytest.mark.asyncio
    @curl_mock
    async def test_returns_empty_on_http_error(
        self, client: UniqloClient, config: AppConfig,
    ):
        url = f"{config.base_url}/E123-000/price-groups/00/stock"
        curl_mock.get(url).mock(return_value=FakeResponse(500))

        with patch("uniqlo_sales_alerter.clients.uniqlo.asyncio.sleep"):
            result = await client.fetch_variant_stock("E123-000", "00")
        assert result == {}


class TestClientLifecycle:
    @pytest.mark.asyncio
    async def test_aclose_idempotent(self, config: AppConfig):
        c = UniqloClient(config)
        await c.aclose()
        await c.aclose()  # should not raise

    @pytest.mark.asyncio
    @curl_mock
    async def test_shared_client_reused_across_calls(
        self, client: UniqloClient, config: AppConfig,
    ):
        """Ensure the same curl_cffi AsyncSession is reused, not recreated."""
        url = f"{config.base_url}/E1-000/price-groups/00"
        curl_mock.get(url).mock(
            return_value=FakeResponse(200, json={"result": {"l2s": []}}),
        )

        await client.fetch_product_l2s("E1-000", "00")
        first_client = client._client

        await client.fetch_product_l2s("E1-000", "00")
        assert client._client is first_client


class TestRateLimitHandling:
    """Tests for 429 / retry / backoff behaviour in _request."""

    @pytest.mark.asyncio
    @curl_mock
    async def test_429_retries_then_succeeds(
        self, client: UniqloClient, config: AppConfig,
    ):
        """A single 429 followed by a 200 should succeed."""
        l2_data = [{"l2Id": "x"}]
        url = f"{config.base_url}/E1-000/price-groups/00"
        route = curl_mock.get(url)
        route.side_effect = [
            FakeResponse(429, headers={"retry-after": "0"}),
            FakeResponse(200, json={"result": {"l2s": l2_data}}),
        ]

        with patch("uniqlo_sales_alerter.clients.uniqlo.asyncio.sleep"):
            result = await client.fetch_product_l2s("E1-000", "00")

        assert len(result) == 1
        assert route.call_count == 2

    @pytest.mark.asyncio
    @curl_mock
    async def test_429_exhausts_retries_returns_empty(
        self, client: UniqloClient, config: AppConfig,
    ):
        """Three consecutive 429s should exhaust retries; L2 returns []."""
        url = f"{config.base_url}/E1-000/price-groups/00"
        curl_mock.get(url).mock(
            return_value=FakeResponse(429, headers={"retry-after": "0"}),
        )

        with patch("uniqlo_sales_alerter.clients.uniqlo.asyncio.sleep"):
            result = await client.fetch_product_l2s("E1-000", "00")

        assert result == []

    @pytest.mark.asyncio
    @curl_mock
    async def test_429_on_stock_retries_then_succeeds(
        self, client: UniqloClient, config: AppConfig,
    ):
        stock_data = {"abc": {"statusCode": "IN_STOCK", "quantity": 3}}
        url = f"{config.base_url}/E1-000/price-groups/00/stock"
        route = curl_mock.get(url)
        route.side_effect = [
            FakeResponse(429, headers={"retry-after": "0"}),
            FakeResponse(200, json={"result": stock_data}),
        ]

        with patch("uniqlo_sales_alerter.clients.uniqlo.asyncio.sleep"):
            result = await client.fetch_variant_stock("E1-000", "00")

        assert result["abc"]["statusCode"] == "IN_STOCK"
        assert route.call_count == 2

    @pytest.mark.asyncio
    @curl_mock
    async def test_429_on_page_fetch_retries(
        self, client: UniqloClient, config: AppConfig,
    ):
        """Pagination should also retry on 429."""
        products = [make_raw_product(product_id="E000001-000", promo_price=10.0)]
        ok_resp = make_api_response(products, total=1)

        route = curl_mock.get(config.base_url)
        route.side_effect = [
            FakeResponse(429, headers={"retry-after": "0"}),
            FakeResponse(200, json=ok_resp),
        ]

        with patch("uniqlo_sales_alerter.clients.uniqlo.asyncio.sleep"):
            result = await client.fetch_sale_products()

        assert len(result) == 1

    @pytest.mark.asyncio
    @curl_mock
    async def test_503_retries_then_succeeds(
        self, client: UniqloClient, config: AppConfig,
    ):
        """503 (service unavailable) should also be retried."""
        l2_data = [{"l2Id": "y"}]
        url = f"{config.base_url}/E1-000/price-groups/00"
        route = curl_mock.get(url)
        route.side_effect = [
            FakeResponse(503),
            FakeResponse(200, json={"result": {"l2s": l2_data}}),
        ]

        with patch("uniqlo_sales_alerter.clients.uniqlo.asyncio.sleep"):
            result = await client.fetch_product_l2s("E1-000", "00")

        assert len(result) == 1
        assert route.call_count == 2

    @pytest.mark.asyncio
    @curl_mock
    async def test_retry_after_header_respected(
        self, client: UniqloClient, config: AppConfig,
    ):
        """When the server sends Retry-After: 7, we should sleep ~7s."""
        l2_data = [{"l2Id": "z"}]
        url = f"{config.base_url}/E1-000/price-groups/00"
        route = curl_mock.get(url)
        route.side_effect = [
            FakeResponse(429, headers={"retry-after": "7"}),
            FakeResponse(200, json={"result": {"l2s": l2_data}}),
        ]

        with patch(
            "uniqlo_sales_alerter.clients.uniqlo.asyncio.sleep",
        ) as mock_sleep:
            await client.fetch_product_l2s("E1-000", "00")

        mock_sleep.assert_awaited_once_with(7.0)

    @pytest.mark.asyncio
    @curl_mock
    async def test_429_prints_to_console(
        self, client: UniqloClient, config: AppConfig, capsys,
    ):
        """A 429 should print a visible message to stdout."""
        url = f"{config.base_url}/E1-000/price-groups/00"
        route = curl_mock.get(url)
        route.side_effect = [
            FakeResponse(429, headers={"retry-after": "0"}),
            FakeResponse(200, json={"result": {"l2s": []}}),
        ]

        with patch("uniqlo_sales_alerter.clients.uniqlo.asyncio.sleep"):
            await client.fetch_product_l2s("E1-000", "00")

        output = capsys.readouterr().out
        assert "[Rate limit]" in output
        assert "429" in output

    @pytest.mark.asyncio
    @curl_mock
    async def test_429_exhausted_prints_gave_up(
        self, client: UniqloClient, config: AppConfig, capsys,
    ):
        """When all retries fail on 429, a 'gave up' message is printed."""
        url = f"{config.base_url}/E1-000/price-groups/00"
        curl_mock.get(url).mock(
            return_value=FakeResponse(429, headers={"retry-after": "0"}),
        )

        with patch("uniqlo_sales_alerter.clients.uniqlo.asyncio.sleep"):
            await client.fetch_product_l2s("E1-000", "00")

        output = capsys.readouterr().out
        assert "Gave up" in output


class TestBackoffHelpers:
    def test_backoff_without_jitter(self):
        assert _backoff_seconds(1, jitter=False) == 2.0
        assert _backoff_seconds(2, jitter=False) == 4.0
        assert _backoff_seconds(3, jitter=False) == 8.0
        assert _backoff_seconds(10, jitter=False) == 60.0  # capped at max

    def test_backoff_with_jitter_in_range(self):
        for _ in range(50):
            val = _backoff_seconds(2, jitter=True)
            assert 2.0 <= val <= 6.0

    @pytest.mark.parametrize("headers,expected", [
        ({"retry-after": "10"}, 10.0),
        ({"retry-after": "999"}, 60.0),
        ({}, None),
        ({"retry-after": "not-a-number"}, None),
    ], ids=["numeric", "capped", "missing", "non_numeric"])
    def test_retry_after(self, headers, expected):
        resp = FakeResponse(429, headers=headers)
        assert _retry_after(resp) == expected
