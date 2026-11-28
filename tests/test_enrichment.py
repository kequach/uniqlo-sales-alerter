"""Tests for watched-variant / ignored-product metadata enrichment."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from uniqlo_sales_alerter.config import AppConfig
from uniqlo_sales_alerter.models.products import UniqloProduct
from uniqlo_sales_alerter.services.enrichment import enrich_config

from .conftest import make_raw_product

_BASE = "https://www.uniqlo.com/de/de/products"


def _client(
    products: list[UniqloProduct] | None = None,
    l2s: list[dict] | None = None,
) -> MagicMock:
    client = MagicMock()
    client.fetch_products_by_ids = AsyncMock(return_value=products or [])
    client.fetch_product_l2s = AsyncMock(return_value=l2s or [])
    return client


def _product(product_id: str, name: str, *, price_group: str = "00") -> UniqloProduct:
    raw = make_raw_product(product_id=product_id, name=name, sizes=["S", "M"])
    raw["priceGroup"] = price_group
    return UniqloProduct.model_validate(raw)


class TestEnrichConfig:
    async def test_fills_missing_metadata(self):
        config = AppConfig.model_validate({
            "filters": {
                "watched_variants": [{"id": "E100000-000", "color": "09", "size": "002"}],
                "ignored_products": [{"id": "E200000-000"}],
            },
        })
        client = _client(
            products=[
                _product("E100000-000", "Shirt"),
                _product("E200000-000", "Jacket", price_group="01"),
            ],
            l2s=[{"color": {"displayCode": "09", "name": "BLACK"}}],
        )

        assert await enrich_config(config, client) is True

        variant = config.filters.watched_variants[0]
        assert (variant.name, variant.size_name, variant.color_name) == ("Shirt", "M", "BLACK")
        assert variant.url == f"{_BASE}/E100000-000/00?colorDisplayCode=09&sizeDisplayCode=002"
        ignored = config.filters.ignored_products[0]
        assert (ignored.name, ignored.url) == ("Jacket", f"{_BASE}/E200000-000/01")
        client.fetch_products_by_ids.assert_awaited_once_with(["E100000-000", "E200000-000"])
        client.fetch_product_l2s.assert_awaited_once_with("E100000-000", "00")

    async def test_complete_entries_skip_the_api(self):
        config = AppConfig.model_validate({
            "filters": {
                "watched_variants": [{
                    "id": "E100000-000", "url": f"{_BASE}/E100000-000/00",
                    "name": "Shirt", "color_name": "BLACK", "size_name": "M",
                }],
                "ignored_products": [
                    {"id": "E200000-000", "name": "Jacket", "url": f"{_BASE}/E200000-000/00"},
                ],
            },
        })
        client = _client()

        assert await enrich_config(config, client) is False
        client.fetch_products_by_ids.assert_not_awaited()

    async def test_unknown_product_still_gets_a_url(self):
        config = AppConfig.model_validate({"filters": {"ignored_products": ["E300000-000"]}})

        assert await enrich_config(config, _client()) is True
        ignored = config.filters.ignored_products[0]
        assert (ignored.name, ignored.url) == ("", f"{_BASE}/E300000-000/00")

    async def test_nothing_resolvable_reports_no_change(self):
        """A variant whose URL exists but whose names can't be resolved is unchanged."""
        config = AppConfig.model_validate({
            "filters": {
                "watched_variants": [{"id": "E400000-000", "url": f"{_BASE}/E400000-000/00"}],
            },
        })

        assert await enrich_config(config, _client()) is False
