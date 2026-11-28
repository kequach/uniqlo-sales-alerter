"""Tests for the sale checker service and filtering logic."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from uniqlo_sales_alerter.config import AppConfig
from uniqlo_sales_alerter.models.products import (
    ChangeReason,
    SaleCheckResult,
    SaleItem,
    StockVariant,
    UniqloProduct,
    stock_bucket,
)
from uniqlo_sales_alerter.services.sale_checker import SaleChecker
from uniqlo_sales_alerter.services.state import (
    CorruptStateError,
    SeenVariantStore,
    StateFileError,
    StateSnapshot,
)
from uniqlo_sales_alerter.services.stock import pick_in_stock_variant

from .conftest import make_raw_product, noop_verify, noop_watched_fetch, sample_deal

_MEN = "MEN"


def _product(raw: dict) -> UniqloProduct:
    return UniqloProduct.model_validate(raw)


def _raw(pid="E001", base=100, promo=40, gender=_MEN, **kw):
    return make_raw_product(
        product_id=pid, base_price=base, promo_price=promo, gender=gender, **kw
    )


class TestUniqloProduct:
    @pytest.mark.parametrize("promo_price,expected", [
        (60, True),
        (None, False),
    ], ids=["on_sale", "no_promo"])
    def test_is_on_sale(self, promo_price, expected):
        p = _product(make_raw_product(base_price=100, promo_price=promo_price))
        assert p.is_on_sale is expected

    @pytest.mark.parametrize("promo_price,expected", [
        (60, 40.0),
        (None, 0.0),
    ], ids=["discounted", "no_promo"])
    def test_discount_percentage(self, promo_price, expected):
        p = _product(make_raw_product(base_price=100, promo_price=promo_price))
        assert p.discount_percentage == expected

    @pytest.mark.parametrize("image_url,expected", [
        ("https://example.com/img.jpg", "https://example.com/img.jpg"),
        (None, None),
    ], ids=["has_image", "no_image"])
    def test_main_image_url(self, image_url, expected):
        p = _product(make_raw_product(image_url=image_url))
        assert p.main_image_url == expected


class TestSaleCheckerFiltering:
    """Tests for the filter logic using mocked API responses."""

    @pytest.fixture()
    def checker(self, sale_config: AppConfig) -> SaleChecker:
        return SaleChecker(sale_config)

    def _apply(self, checker: SaleChecker, raw_products: list[dict]):
        products = [_product(r) for r in raw_products]
        sale_products = [p for p in products if p.is_on_sale]
        return checker._apply_filters(sale_products)

    def test_filters_by_min_discount(self, checker: SaleChecker):
        products = [
            _raw("E001", promo=50),
            _raw("E002", promo=70),
        ]
        result = self._apply(checker, products)
        assert len(result) == 1
        assert result[0].product_id == "E001"

    def test_filters_by_gender(self, checker: SaleChecker):
        products = [
            _raw("E001", gender=_MEN),
            _raw("E002", gender="WOMEN"),
        ]
        result = self._apply(checker, products)
        assert len(result) == 1
        assert result[0].product_id == "E001"

    def test_unisex_passes_any_gender_filter(self, checker: SaleChecker):
        products = [_raw("E001", gender="UNISEX")]
        result = self._apply(checker, products)
        assert len(result) == 1

    def test_filters_by_size(self, checker: SaleChecker):
        products = [
            _raw("E001", sizes=["M", "L"]),
            _raw("E002", sizes=["XXS"]),
        ]
        result = self._apply(checker, products)
        assert len(result) == 1
        assert result[0].product_id == "E001"

    def test_available_sizes_only_matching(self, checker: SaleChecker):
        """available_sizes should contain only sizes that are both in-stock and configured."""
        products = [_raw("E001", sizes=["S", "M", "L", "XL"])]
        result = self._apply(checker, products)
        assert len(result) == 1
        assert set(result[0].available_sizes) == {"M", "L"}

    def test_available_sizes_preserves_order(self, checker: SaleChecker):
        products = [_raw("E001", sizes=["XL", "L", "M", "S"])]
        result = self._apply(checker, products)
        assert result[0].available_sizes == ["L", "M"]

    def test_variant_urls_per_matching_size(self, checker: SaleChecker):
        """Each matching size gets its own URL with the correct sizeDisplayCode."""
        products = [_raw("E001", sizes=["S", "M", "L", "XL"])]
        result = self._apply(checker, products)
        deal = result[0]
        assert len(deal.product_urls) == 2
        assert len(deal.product_urls) == len(deal.available_sizes)
        for url in deal.product_urls:
            assert "colorDisplayCode=00" in url
            assert "sizeDisplayCode=" in url
            assert "/E001/00?" in url

    def test_variant_urls_include_correct_display_codes(
        self, checker: SaleChecker
    ):
        products = [_raw("E001", sizes=["M"])]
        result = self._apply(checker, products)
        assert len(result[0].product_urls) == 1
        assert "sizeDisplayCode=001" in result[0].product_urls[0]

    def test_pants_size_match(self, checker: SaleChecker):
        products = [_raw("E001", sizes=["32inch"])]
        result = self._apply(checker, products)
        assert len(result) == 1

    def test_shoe_size_match(self):
        config = AppConfig.model_validate({
            "filters": {
                "gender": ["men"],
                "min_sale_percentage": 40,
                "sizes": {"shoes": ["42", "42.5"]},
            },
        })
        checker = SaleChecker(config)
        products = [
            _raw("E001", sizes=["41", "42", "43"]),
            _raw("E002", sizes=["38", "39"]),
        ]
        result = self._apply(checker, products)
        assert len(result) == 1
        assert result[0].product_id == "E001"
        assert result[0].available_sizes == ["42"]

    def test_one_size_match(self):
        config = AppConfig.model_validate({
            "filters": {
                "gender": ["men"],
                "min_sale_percentage": 40,
                "sizes": {"one_size": True},
            },
        })
        checker = SaleChecker(config)
        products = [
            _raw("E001", sizes=["One Size"]),
            _raw("E002", sizes=["S", "M"]),
        ]
        result = self._apply(checker, products)
        assert len(result) == 1
        assert result[0].product_id == "E001"
        assert result[0].available_sizes == ["One Size"]

    def test_one_size_disabled_by_default(self, checker: SaleChecker):
        """One Size products don't match unless one_size=true."""
        products = [_raw("E001", sizes=["One Size"])]
        result = self._apply(checker, products)
        assert len(result) == 0

    def test_mixed_size_categories(self):
        """Clothing + shoes + one_size all contribute to the size filter."""
        config = AppConfig.model_validate({
            "filters": {
                "gender": ["men", "women"],
                "min_sale_percentage": 40,
                "sizes": {
                    "clothing": ["M"],
                    "shoes": ["42"],
                    "one_size": True,
                },
            },
        })
        checker = SaleChecker(config)
        products = [
            _raw("E001", sizes=["M", "L"]),
            _raw("E002", sizes=["42", "43"]),
            _raw("E003", sizes=["One Size"]),
            _raw("E004", sizes=["XS"]),
        ]
        result = self._apply(checker, products)
        ids = {r.product_id for r in result}
        assert ids == {"E001", "E002", "E003"}

    def test_watched_product_bypasses_discount_filter(self, checker: SaleChecker):
        products = [_raw("E999999-001", promo=95)]
        result = self._apply(checker, products)
        assert len(result) == 1
        assert result[0].is_watched is True
        assert result[0].discount_percentage == 5.0

    def test_watched_product_includes_filter_and_watched_sizes(
        self, checker: SaleChecker,
    ):
        """Watched items include the watched URL's size plus any filter-matching sizes."""
        products = [_raw("E999999-001", promo=95, sizes=["XS", "M", "XXL"])]
        result = self._apply(checker, products)
        assert len(result) == 1
        # M matches both the size filter and the watched URL (sizeDisplayCode=002)
        assert result[0].available_sizes == ["M"]

    def test_watched_size_outside_filter_is_included(self):
        """A watched variant's size is included even when the global size filter omits it."""
        config = AppConfig.model_validate({
            "filters": {
                "gender": ["men"],
                "min_sale_percentage": 40,
                "sizes": {"clothing": ["L"]},
                "watched_variants": [
                    {"id": "E999999-001", "color": "09", "size": "001"},
                ],
            },
        })
        checker = SaleChecker(config)
        # sizes: XS=001, M=002, L=003
        products = [_raw("E999999-001", promo=95, sizes=["XS", "M", "L"])]
        result = self._apply(checker, products)
        assert len(result) == 1
        # L from filter + XS from watched URL (sizeDisplayCode=001)
        assert "L" in result[0].available_sizes
        assert "XS" in result[0].available_sizes

    def test_sorted_by_discount_descending(self, checker: SaleChecker):
        products = [
            _raw("E001", promo=55),
            _raw("E002", promo=30),
        ]
        result = self._apply(checker, products)
        assert result[0].product_id == "E002"
        assert result[1].product_id == "E001"

    def test_empty_products(self, checker: SaleChecker):
        assert self._apply(checker, []) == []

    def test_no_size_filter_passes_everything(self, default_config: AppConfig):
        checker = SaleChecker(default_config)
        products = [_raw("E001", sizes=["XXS"])]
        result = self._apply(checker, products)
        assert len(result) == 1

    def test_no_size_filter_shows_all_available_sizes(
        self, default_config: AppConfig
    ):
        checker = SaleChecker(default_config)
        products = [_raw("E001", sizes=["S", "M", "L", "XL"])]
        result = self._apply(checker, products)
        assert result[0].available_sizes == ["S", "M", "L", "XL"]

    def test_out_of_stock_sizes_excluded(self, checker: SaleChecker):
        """Product only has XS in stock — doesn't match configured M/L/32inch."""
        products = [_raw("E001", sizes=["XS"])]
        result = self._apply(checker, products)
        assert len(result) == 0

    def test_partial_size_availability(self, checker: SaleChecker):
        """Only M is available but L is out of stock; M should still appear."""
        products = [_raw("E001", sizes=["M"])]
        result = self._apply(checker, products)
        assert len(result) == 1
        assert result[0].available_sizes == ["M"]


class TestIgnoredKeywords:
    """Tests for the ignored_keywords filter (case-insensitive substring match)."""

    @staticmethod
    def _checker_with_keywords(keywords: list[str], **extra_filters) -> SaleChecker:
        filters = {
            "gender": ["men"],
            "min_sale_percentage": 40,
            "sizes": {"clothing": ["M", "L"]},
            "ignored_keywords": keywords,
            **extra_filters,
        }
        return SaleChecker(AppConfig.model_validate({"filters": filters}))

    @staticmethod
    def _apply(checker: SaleChecker, raw_products: list[dict]):
        products = [_product(r) for r in raw_products]
        sale_products = [p for p in products if p.is_on_sale]
        return checker._apply_filters(sale_products)

    def test_keyword_filters_product(self):
        checker = self._checker_with_keywords(["oxford hemd"])
        products = [_raw("E001", name="Oxford Hemd (Regular Fit)")]
        assert len(self._apply(checker, products)) == 0

    def test_keyword_case_insensitive(self):
        checker = self._checker_with_keywords(["oxford hemd"])
        products = [_raw("E001", name="OXFORD HEMD (Slim Fit)")]
        assert len(self._apply(checker, products)) == 0

    def test_keyword_partial_match(self):
        checker = self._checker_with_keywords(["oversized"])
        products = [_raw("E001", name="Satin Bluse (oversized, kurz, Halbarm)")]
        assert len(self._apply(checker, products)) == 0

    def test_keyword_no_match_passes(self):
        checker = self._checker_with_keywords(["oxford hemd"])
        products = [_raw("E001", name="Supima Cotton T-Shirt")]
        result = self._apply(checker, products)
        assert len(result) == 1
        assert result[0].product_id == "E001"

    def test_keyword_watched_takes_precedence(self):
        checker = self._checker_with_keywords(
            ["oversized"],
            watched_variants=[
                {"id": "E001", "color": "09", "size": "002"},
            ],
        )
        products = [_raw("E001", name="Oversized Shirt", promo=95)]
        result = self._apply(checker, products)
        assert len(result) == 1
        assert result[0].is_watched is True

    def test_multiple_keywords(self):
        checker = self._checker_with_keywords(["oxford", "oversized"])
        products = [
            _raw("E001", name="Oxford Hemd"),
            _raw("E002", name="Oversized Jacket"),
            _raw("E003", name="Supima Cotton T-Shirt"),
        ]
        result = self._apply(checker, products)
        assert len(result) == 1
        assert result[0].product_id == "E003"


def _make_l2(size_name: str, size_dc: str, color_name: str, color_dc: str, l2id: str):
    """Helper to build a minimal L2 variant dict."""
    return {
        "l2Id": l2id,
        "size": {"name": size_name, "displayCode": size_dc},
        "color": {"name": color_name, "displayCode": color_dc},
    }


class TestStockVerification:
    """Tests for pick_in_stock_variant and stock verification."""

    @staticmethod
    def _variant(color_dc: str, color_name: str, qty: int, status: str = "IN_STOCK"):
        return StockVariant(
            color_display_code=color_dc, size_display_code="004",
            color_name=color_name, quantity=qty, status=status,
        )

    def test_picks_highest_quantity_color(self):
        l2s = [
            _make_l2("M", "004", "RED", "15", "A1"),
            _make_l2("M", "004", "BLUE", "64", "A2"),
        ]
        stock = {
            "A1": {"statusCode": "LOW_STOCK", "quantity": 1},
            "A2": {"statusCode": "IN_STOCK", "quantity": 50},
        }
        assert pick_in_stock_variant("M", l2s, stock) == self._variant("64", "BLUE", 50)

    def test_returns_none_when_all_out_of_stock(self):
        l2s = [_make_l2("M", "004", "RED", "15", "A1")]
        stock = {"A1": {"statusCode": "STOCK_OUT", "quantity": 0}}
        assert pick_in_stock_variant("M", l2s, stock) is None

    def test_ignores_wrong_sizes(self):
        l2s = [
            _make_l2("S", "003", "RED", "15", "A1"),
            _make_l2("M", "004", "RED", "15", "A2"),
        ]
        stock = {
            "A1": {"statusCode": "IN_STOCK", "quantity": 100},
            "A2": {"statusCode": "STOCK_OUT", "quantity": 0},
        }
        assert pick_in_stock_variant("M", l2s, stock) is None  # only M matters, and it's out

    def test_size_match_is_case_insensitive(self):
        l2s = [_make_l2("One Size", "999", "RED", "15", "A1")]
        stock = {"A1": {"statusCode": "IN_STOCK", "quantity": 3}}
        variant = pick_in_stock_variant("ONE SIZE", l2s, stock)
        assert variant is not None and variant.color_name == "RED"

    @pytest.mark.parametrize("watched,linked,quantities,expected", [
        pytest.param(["15"], None, (5, 50), "15", id="watched_wins_over_more_units"),
        pytest.param(["15"], None, (0, 50), "64", id="watched_sold_out_falls_back"),
        pytest.param(["64"], "15", (50, 1), "64", id="watched_wins_over_linked"),
        pytest.param([], "15", (5, 50), "15", id="linked_kept_over_more_units"),
        pytest.param([], "15", (2, 50), "64", id="linked_yields_when_running_low"),
        pytest.param([], "15", (2, 3), "15", id="linked_kept_when_all_run_low"),
        pytest.param([], "15", (0, 50), "64", id="linked_sold_out"),
        pytest.param([], None, (5, 50), "64", id="no_preference_most_units"),
    ])
    def test_colour_preferences(
        self,
        watched: list[str],
        linked: str | None,
        quantities: tuple[int, int],
        expected: str,
    ):
        """Watched colours win outright; the linked colour stays while it isn't low."""
        l2s = [
            _make_l2("M", "004", "RED", "15", "A1"),
            _make_l2("M", "004", "BLUE", "64", "A2"),
        ]
        stock = {
            l2_id: {"statusCode": "IN_STOCK" if qty else "STOCK_OUT", "quantity": qty}
            for l2_id, qty in zip(("A1", "A2"), quantities, strict=True)
        }
        variant = pick_in_stock_variant(
            "M", l2s, stock,
            watched_colors=watched, linked_color=linked, low_stock_threshold=3,
        )
        assert variant is not None and variant.color_display_code == expected

    @pytest.mark.asyncio
    async def test_verify_stock_drops_oos_sizes(self, sale_config: AppConfig):
        checker = SaleChecker(sale_config)
        item = sample_deal(
            product_id="E001", discount_percentage=60,
            available_sizes=["M", "L"], product_urls=["url_m", "url_l"],
            price_group="00",
        )
        l2s = [
            _make_l2("M", "004", "RED", "15", "A1"),
            _make_l2("L", "005", "RED", "15", "A2"),
        ]
        stock = {
            "A1": {"statusCode": "STOCK_OUT", "quantity": 0},
            "A2": {"statusCode": "IN_STOCK", "quantity": 5},
        }
        with (
            patch.object(
                checker._client, "fetch_product_l2s",
                new_callable=AsyncMock, return_value=l2s,
            ),
            patch.object(
                checker._client, "fetch_variant_stock",
                new_callable=AsyncMock, return_value=stock,
            ),
        ):
            result = await checker._verify_stock([item])

        assert len(result) == 1
        assert result[0].available_sizes == ["L"]
        assert "colorDisplayCode=15" in result[0].product_urls[0]
        assert result[0].color_names == ["RED"]
        assert result[0].stock_quantities == [5]
        assert result[0].stock_statuses == ["IN_STOCK"]

    @pytest.mark.asyncio
    async def test_verify_stock_drops_item_when_all_oos(
        self, sale_config: AppConfig,
    ):
        """When a reliable stock API reports 100% OOS the item is dropped."""
        checker = SaleChecker(sale_config)
        item = sample_deal(
            product_id="E001", discount_percentage=60,
            available_sizes=["M"], product_urls=["url_m"], price_group="00",
        )
        l2s = [_make_l2("M", "004", "RED", "15", "A1")]
        stock = {"A1": {"statusCode": "STOCK_OUT", "quantity": 0}}
        with (
            patch.object(
                checker._client, "fetch_product_l2s",
                new_callable=AsyncMock, return_value=l2s,
            ),
            patch.object(
                checker._client, "fetch_variant_stock",
                new_callable=AsyncMock, return_value=stock,
            ),
        ):
            result = await checker._verify_stock([item])

        assert len(result) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("country", ["ph/en", "th/en"])
    async def test_former_v3_countries_use_real_stock(self, country: str):
        """PH/TH now trust v5 stock: OOS sizes drop, URLs use display codes."""
        config = AppConfig.model_validate({
            "uniqlo": {"country": country},
            "filters": {"gender": ["men"], "min_sale_percentage": 40},
        })
        checker = SaleChecker(config)
        item = sample_deal(
            product_id="E001", discount_percentage=60,
            available_sizes=["M", "L"], product_urls=["url_m", "url_l"],
            price_group="00",
        )
        l2s = [
            _make_l2("M", "004", "RED", "15", "A1"),
            _make_l2("L", "005", "RED", "15", "A2"),
        ]
        stock = {
            "A1": {"statusCode": "STOCK_OUT", "quantity": 0},
            "A2": {"statusCode": "IN_STOCK", "quantity": 7},
        }
        with (
            patch.object(
                checker._client, "fetch_product_l2s",
                new_callable=AsyncMock, return_value=l2s,
            ),
            patch.object(
                checker._client, "fetch_variant_stock",
                new_callable=AsyncMock, return_value=stock,
            ),
        ):
            result = await checker._verify_stock([item])

        assert [deal.available_sizes for deal in result] == [["L"]]
        assert result[0].product_urls == [
            f"https://www.uniqlo.com/{country}/products/E001/00"
            "?colorDisplayCode=15&sizeDisplayCode=005",
        ]
        assert result[0].stock_quantities == [7]

    @pytest.mark.asyncio
    async def test_verify_stock_drops_partial_oos(
        self, sale_config: AppConfig
    ):
        """When stock has a mix of statuses and no wanted sizes are in stock,
        the item is dropped (the stock data is considered reliable)."""
        checker = SaleChecker(sale_config)
        item = sample_deal(
            product_id="E001", discount_percentage=60,
            available_sizes=["M"], product_urls=["url_m"], price_group="00",
        )
        l2s = [
            _make_l2("M", "004", "RED", "15", "A1"),
            _make_l2("S", "003", "BLUE", "64", "A2"),
        ]
        stock = {
            "A1": {"statusCode": "STOCK_OUT", "quantity": 0},
            "A2": {"statusCode": "IN_STOCK", "quantity": 5},
        }
        with (
            patch.object(
                checker._client, "fetch_product_l2s",
                new_callable=AsyncMock, return_value=l2s,
            ),
            patch.object(
                checker._client, "fetch_variant_stock",
                new_callable=AsyncMock, return_value=stock,
            ),
        ):
            result = await checker._verify_stock([item])

        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_verify_stock_keeps_item_on_api_failure(
        self, sale_config: AppConfig
    ):
        """When stock API fails, keep original listing data."""
        checker = SaleChecker(sale_config)
        item = sample_deal(
            product_id="E001", discount_percentage=60,
            available_sizes=["M"], product_urls=["url_m"], price_group="00",
        )
        with (
            patch.object(
                checker._client, "fetch_product_l2s",
                new_callable=AsyncMock, return_value=[],
            ),
            patch.object(
                checker._client, "fetch_variant_stock",
                new_callable=AsyncMock, return_value={},
            ),
        ):
            result = await checker._verify_stock([item])

        assert len(result) == 1
        assert result[0].available_sizes == ["M"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error", [RuntimeError("boom"), asyncio.CancelledError()],
        ids=["exception", "stray_cancellation"],
    )
    async def test_verify_stock_keeps_item_when_lookup_raises(
        self, sale_config: AppConfig, error: BaseException,
    ):
        """A raising lookup keeps the listing data and never leaks into the deals."""
        checker = SaleChecker(sale_config)
        item = sample_deal(
            product_id="E001", discount_percentage=60,
            available_sizes=["M"], product_urls=["url_m"], price_group="00",
        )
        with (
            patch.object(
                checker._client, "fetch_product_l2s",
                new_callable=AsyncMock, side_effect=error,
            ),
            patch.object(
                checker._client, "fetch_variant_stock",
                new_callable=AsyncMock, return_value={},
            ),
        ):
            result = await checker._verify_stock([item])

        assert result == [item]


class TestLinkedColour:
    """A size keeps linking the same colour while it stays in stock."""

    # Size code 001 matches the size of the listed product (see make_raw_product).
    _L2S = (
        _make_l2("M", "001", "RED", "15", "A1"),
        _make_l2("M", "001", "BLUE", "64", "A2"),
    )

    @staticmethod
    def _stock(red: int, blue: int) -> dict[str, dict[str, object]]:
        return {
            l2_id: {"statusCode": "IN_STOCK" if qty else "STOCK_OUT", "quantity": qty}
            for l2_id, qty in (("A1", red), ("A2", blue))
        }

    async def _check(
        self, checker: SaleChecker, *, red: int = 0, blue: int = 0, lookup_fails: bool = False,
    ) -> SaleItem:
        with (
            patch.object(
                checker._client, "fetch_sale_products",
                new_callable=AsyncMock, return_value=[_product(_raw("E001", sizes=["M"]))],
            ),
            patch.object(
                checker._client, "fetch_product_l2s",
                new_callable=AsyncMock, return_value=[] if lookup_fails else list(self._L2S),
            ),
            patch.object(
                checker._client, "fetch_variant_stock",
                new_callable=AsyncMock, return_value=self._stock(red, blue),
            ),
            noop_watched_fetch(checker),
        ):
            result = await checker.check()
        [deal] = result.matching_deals
        return deal

    @pytest.mark.asyncio
    async def test_more_units_of_another_colour_do_not_move_the_link(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """Without stickiness, BLUE would take over and be tagged NEW VARIANT."""
        checker = SaleChecker(sale_config, state_file=tmp_path / "state.json")
        first = await self._check(checker, red=10, blue=9)
        second = await self._check(checker, red=8, blue=9)

        assert first.color_names == second.color_names == ["RED"]
        assert second.variant_changes == [[]]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("red", [
        pytest.param(0, id="linked_sold_out"),
        pytest.param(2, id="linked_running_low"),
    ])
    async def test_link_moves_when_the_linked_colour_sells_out_or_runs_low(
        self, sale_config: AppConfig, tmp_path: Path, red: int,
    ):
        checker = SaleChecker(sale_config, state_file=tmp_path / "state.json")
        await self._check(checker, red=10, blue=9)
        second = await self._check(checker, red=red, blue=9)

        assert second.color_names == ["BLUE"]
        assert ChangeReason.NEW_VARIANT in second.variant_changes[0]

    @pytest.mark.asyncio
    async def test_failed_stock_lookup_keeps_the_linked_colour(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """The listing's colour (00) must not look new, nor push RED out as sold out."""
        checker = SaleChecker(sale_config, state_file=tmp_path / "state.json")
        await self._check(checker, red=10, blue=9)
        unverified = await self._check(checker, lookup_fails=True)
        recovered = await self._check(checker, red=8, blue=9)

        assert "colorDisplayCode=15" in unverified.product_urls[0]
        assert unverified.variant_changes == [[]]
        assert recovered.color_names == ["RED"]
        assert recovered.variant_changes == [[]]

    def test_linked_colours_come_from_the_variants_recorded_in_stock(self):
        snapshot = StateSnapshot(
            stock_buckets={
                "E001:15:004": "in",
                "E001:64:004": "oos",
                "e002:09:003": "low",
                "E003:01:002": "in",
                "E003:02:002": "in",
                "malformed": "in",
            },
            last_seen={
                "E003:01:002": "2026-11-01T00:00:00+00:00",
                "E003:02:002": "2026-11-02T00:00:00+00:00",
            },
        )
        assert SeenVariantStore.linked_colors(snapshot) == {
            "E001": {"004": "15"},
            "E002": {"003": "09"},
            "E003": {"002": "02"},
        }


class TestSaleCheckerCheck:
    @pytest.mark.asyncio
    async def test_check_tracks_new_deals(self, sale_config: AppConfig, tmp_path: Path):
        state_file = tmp_path / ".seen_variants.json"
        checker = SaleChecker(sale_config, state_file=state_file)
        products = [
            _product(_raw("E001")),
            _product(_raw("E002", promo=30)),
        ]
        with (
            patch.object(
                checker._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
                return_value=products,
            ),
            noop_verify(checker),
            noop_watched_fetch(checker),
        ):
            result1 = await checker.check()
            assert len(result1.matching_deals) == 2
            assert len(result1.new_deals) == 2

            result2 = await checker.check()
            assert len(result2.matching_deals) == 2
            assert len(result2.new_deals) == 0

    @pytest.mark.asyncio
    async def test_check_detects_newly_added_deal(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        state_file = tmp_path / ".seen_variants.json"
        checker = SaleChecker(sale_config, state_file=state_file)
        products_v1 = [_product(_raw("E001"))]
        products_v2 = [
            _product(_raw("E001")),
            _product(_raw("E002", promo=30)),
        ]
        with (
            patch.object(
                checker._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
            ) as mock,
            noop_verify(checker),
            noop_watched_fetch(checker),
        ):
            mock.return_value = products_v1
            await checker.check()

            mock.return_value = products_v2
            result = await checker.check()
            assert len(result.new_deals) == 1
            assert result.new_deals[0].product_id == "E002"

    @pytest.mark.asyncio
    async def test_state_persists_across_instances(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """With notify_on=new_deals, a new instance remembers previous deals."""
        sale_config.notifications.notify_on = "new_deals"
        state_file = tmp_path / ".seen_variants.json"
        products = [_product(_raw("E001"))]

        checker1 = SaleChecker(sale_config, state_file=state_file)
        with (
            patch.object(
                checker1._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
                return_value=products,
            ),
            noop_verify(checker1),
            noop_watched_fetch(checker1),
        ):
            result1 = await checker1.check()
            assert len(result1.new_deals) == 1

        assert state_file.exists()

        checker2 = SaleChecker(sale_config, state_file=state_file)
        with (
            patch.object(
                checker2._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
                return_value=products,
            ),
            noop_verify(checker2),
            noop_watched_fetch(checker2),
        ):
            result2 = await checker2.check()
            assert len(result2.new_deals) == 0

    @pytest.mark.asyncio
    async def test_new_variant_detected_as_new(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """When a product gains a new size variant, it counts as a new deal."""
        state_file = tmp_path / ".seen_variants.json"
        products_v1 = [_product(_raw("E001", sizes=["M"]))]
        products_v2 = [_product(_raw("E001", sizes=["M", "L"]))]

        checker = SaleChecker(sale_config, state_file=state_file)
        with (
            patch.object(
                checker._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
            ) as mock,
            noop_verify(checker),
            noop_watched_fetch(checker),
        ):
            mock.return_value = products_v1
            result1 = await checker.check()
            assert len(result1.new_deals) == 1

            mock.return_value = products_v2
            result2 = await checker.check()
            assert len(result2.new_deals) == 1
            assert "L" in result2.new_deals[0].available_sizes

    @pytest.mark.asyncio
    async def test_price_change_detected_as_new(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """When a product's discount percentage changes, it counts as a new deal."""
        state_file = tmp_path / ".seen_variants.json"
        products_v1 = [_product(_raw("E001", base=100, promo=40))]  # 60% off
        products_v2 = [_product(_raw("E001", base=100, promo=30))]  # 70% off

        checker = SaleChecker(sale_config, state_file=state_file)
        with (
            patch.object(
                checker._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
            ) as mock,
            noop_verify(checker),
            noop_watched_fetch(checker),
        ):
            mock.return_value = products_v1
            result1 = await checker.check()
            assert len(result1.new_deals) == 1

            mock.return_value = products_v2
            result2 = await checker.check()
            assert len(result2.new_deals) == 1, (
                "A price change should make the deal new again"
            )
            assert result2.new_deals[0].discount_percentage == 70.0

    @pytest.mark.asyncio
    async def test_corrupt_state_file_starts_fresh(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        sale_config.notifications.notify_on = "new_deals"
        state_file = tmp_path / ".seen_variants.json"
        state_file.write_text("not valid json!!!", encoding="utf-8")

        checker = SaleChecker(sale_config, state_file=state_file)

        products = [_product(_raw("E001"))]
        with (
            patch.object(
                checker._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
                return_value=products,
            ),
            noop_verify(checker),
            noop_watched_fetch(checker),
        ):
            result = await checker.check()
            assert len(result.new_deals) == 1

    @pytest.mark.asyncio
    async def test_state_file_format(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """The state file contains variant keys as product:color:size:discount."""
        state_file = tmp_path / ".seen_variants.json"
        products = [_product(_raw("E001", sizes=["M"]))]

        checker = SaleChecker(sale_config, state_file=state_file)
        with (
            patch.object(
                checker._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
                return_value=products,
            ),
            noop_verify(checker),
            noop_watched_fetch(checker),
        ):
            await checker.check()

        data = json.loads(state_file.read_text(encoding="utf-8"))
        assert "updated_at" in data
        assert isinstance(data["variants"], list)
        assert len(data["variants"]) > 0
        for key in data["variants"]:
            parts = key.split(":")
            assert len(parts) == 4, f"Expected product:color:size:discount, got {key}"


class TestAllThenNewMode:
    """Tests for the all_then_new notification mode."""

    @pytest.mark.asyncio
    async def test_ignores_state_file_on_startup(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """all_then_new does not load the state file, so first check reports all."""
        state_file = tmp_path / ".seen_variants.json"
        products = [_product(_raw("E001"))]

        # First instance: run a check so the state file is written.
        checker1 = SaleChecker(sale_config, state_file=state_file)
        with (
            patch.object(
                checker1._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
                return_value=products,
            ),
            noop_verify(checker1),
            noop_watched_fetch(checker1),
        ):
            await checker1.check()
        assert state_file.exists()

        # Second instance (simulates restart): state file is ignored.
        checker2 = SaleChecker(sale_config, state_file=state_file)
        with (
            patch.object(
                checker2._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
                return_value=products,
            ),
            noop_verify(checker2),
            noop_watched_fetch(checker2),
        ):
            result = await checker2.check()
            assert len(result.new_deals) == 1, (
                "all_then_new should treat everything as new on startup"
            )

    @pytest.mark.asyncio
    async def test_subsequent_checks_only_new(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """After the first check, only genuinely new variants are flagged."""
        state_file = tmp_path / ".seen_variants.json"
        products = [_product(_raw("E001"))]

        checker = SaleChecker(sale_config, state_file=state_file)
        with (
            patch.object(
                checker._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
                return_value=products,
            ),
            noop_verify(checker),
            noop_watched_fetch(checker),
        ):
            result1 = await checker.check()
            assert len(result1.new_deals) == 1

            result2 = await checker.check()
            assert len(result2.new_deals) == 0

    @pytest.mark.asyncio
    async def test_new_deals_mode_loads_state(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """Contrast: new_deals mode loads state and suppresses already-seen deals."""
        state_file = tmp_path / ".seen_variants.json"
        products = [_product(_raw("E001"))]

        # Run once with all_then_new to populate the state file.
        checker1 = SaleChecker(sale_config, state_file=state_file)
        with (
            patch.object(
                checker1._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
                return_value=products,
            ),
            noop_verify(checker1),
            noop_watched_fetch(checker1),
        ):
            await checker1.check()

        # Switch to new_deals mode and create a fresh instance.
        sale_config.notifications.notify_on = "new_deals"
        checker2 = SaleChecker(sale_config, state_file=state_file)
        with (
            patch.object(
                checker2._client,
                "fetch_sale_products",
                new_callable=AsyncMock,
                return_value=products,
            ),
            noop_verify(checker2),
            noop_watched_fetch(checker2),
        ):
            result = await checker2.check()
            assert len(result.new_deals) == 0, (
                "new_deals mode should suppress already-seen variants on startup"
            )


class TestSuppressLowStockReAlert:
    """Regression: suppressed low-stock variants must not re-alert forever.

    With ``suppress_low_stock_alerts`` on, a low-stock variant is kept
    out of the persisted seen-set so it can re-alert once it climbs back
    above the threshold.  Change classification must honour the same
    rule — otherwise the variant is never persisted yet is re-reported
    as ``NEW`` on every single run.
    """

    @staticmethod
    def _low_item():
        return sample_deal(
            product_id="E700-000",
            available_sizes=["M"],
            product_urls=[
                "https://www.uniqlo.com/de/de/products/E700-000/00"
                "?colorDisplayCode=09&sizeDisplayCode=004",
            ],
            color_names=["BLACK"],
            stock_quantities=[1],
            stock_statuses=["LOW_STOCK"],
        )

    def test_classify_skips_suppressed_low_stock_variant(self, tmp_path: Path):
        """A suppressed low-stock variant yields no change reasons."""
        store = SeenVariantStore(
            tmp_path / "s.json",
            suppress_low_stock=True,
            low_stock_threshold=3,
        )
        item = self._low_item()
        # Persistence already excludes the low-stock variant ...
        assert store.current_variant_keys(item) == set()
        # ... so classification must not report it as NEW.
        changes, prev_disc = store.classify_item(item, set(), {})
        assert changes == [[]]
        assert prev_disc is None

    @pytest.mark.asyncio
    async def test_suppressed_low_stock_only_deal_never_fires(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """A low-stock-only deal stays silent across repeated checks."""
        sale_config.notifications.notify_on = "new_deals"
        sale_config.notifications.suppress_low_stock_alerts = True
        sale_config.notifications.low_stock_threshold = 3
        state_file = tmp_path / ".seen_variants.json"
        checker = SaleChecker(sale_config, state_file=state_file)

        async def fake_verify(_items, **_):
            return [self._low_item()]

        with (
            patch.object(
                checker._client, "fetch_sale_products",
                new_callable=AsyncMock, return_value=[_product(_raw("E700-000"))],
            ),
            patch.object(
                checker, "_verify_stock",
                new_callable=AsyncMock, side_effect=fake_verify,
            ),
            noop_watched_fetch(checker),
        ):
            r1 = await checker.check()
            r2 = await checker.check()
            r3 = await checker.check()

        assert r1.new_deals == [], "low-stock-only deal should be deferred, not fired"
        assert r2.new_deals == []
        assert r3.new_deals == []

    @pytest.mark.asyncio
    async def test_suppressed_mixed_deal_fires_once_for_in_stock_size(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """An in-stock size still fires once; the low-stock size is deferred."""
        sale_config.notifications.notify_on = "new_deals"
        sale_config.notifications.suppress_low_stock_alerts = True
        sale_config.notifications.low_stock_threshold = 3
        state_file = tmp_path / ".seen_variants.json"
        checker = SaleChecker(sale_config, state_file=state_file)

        def _mixed():
            return sample_deal(
                product_id="E701-000",
                available_sizes=["M", "L"],
                product_urls=[
                    "https://www.uniqlo.com/de/de/products/E701-000/00"
                    "?colorDisplayCode=09&sizeDisplayCode=004",
                    "https://www.uniqlo.com/de/de/products/E701-000/00"
                    "?colorDisplayCode=09&sizeDisplayCode=005",
                ],
                color_names=["BLACK", "BLACK"],
                stock_quantities=[5, 1],
                stock_statuses=["IN_STOCK", "LOW_STOCK"],
            )

        async def fake_verify(_items, **_):
            return [_mixed()]

        with (
            patch.object(
                checker._client, "fetch_sale_products",
                new_callable=AsyncMock, return_value=[_product(_raw("E701-000"))],
            ),
            patch.object(
                checker, "_verify_stock",
                new_callable=AsyncMock, side_effect=fake_verify,
            ),
            noop_watched_fetch(checker),
        ):
            r1 = await checker.check()
            r2 = await checker.check()

        # In-stock M fires once; low-stock L is deferred (no change tag).
        assert len(r1.new_deals) == 1
        assert r1.new_deals[0].variant_changes[0] == [ChangeReason.NEW]
        assert r1.new_deals[0].variant_changes[1] == []
        # Second run: M already seen, L still deferred → nothing new.
        assert r2.new_deals == []

    @pytest.mark.asyncio
    async def test_all_then_new_catchup_respects_suppress(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """The all_then_new catch-up batch must not leak suppressed deals.

        On the first check after a restart/config-reload, ``all_then_new``
        dispatches a full snapshot.  A low-stock-only deal must still be
        held back when suppression is on — otherwise every reload would
        re-send it, making the setting appear ignored.
        """
        sale_config.notifications.notify_on = "all_then_new"
        sale_config.notifications.suppress_low_stock_alerts = True
        sale_config.notifications.low_stock_threshold = 3
        state_file = tmp_path / ".seen_variants.json"
        checker = SaleChecker(sale_config, state_file=state_file)

        def _in_stock():
            return sample_deal(
                product_id="E710-000",
                available_sizes=["M"],
                product_urls=[
                    "https://www.uniqlo.com/de/de/products/E710-000/00"
                    "?colorDisplayCode=09&sizeDisplayCode=004",
                ],
                color_names=["BLACK"],
                stock_quantities=[5],
                stock_statuses=["IN_STOCK"],
            )

        def _low_only():
            return sample_deal(
                product_id="E711-000",
                available_sizes=["M"],
                product_urls=[
                    "https://www.uniqlo.com/de/de/products/E711-000/00"
                    "?colorDisplayCode=09&sizeDisplayCode=004",
                ],
                color_names=["BLACK"],
                stock_quantities=[1],
                stock_statuses=["LOW_STOCK"],
            )

        async def fake_verify(_items, **_):
            return [_in_stock(), _low_only()]

        with (
            patch.object(
                checker._client, "fetch_sale_products",
                new_callable=AsyncMock,
                return_value=[_product(_raw("E710-000")), _product(_raw("E711-000"))],
            ),
            patch.object(
                checker, "_verify_stock",
                new_callable=AsyncMock, side_effect=fake_verify,
            ),
            noop_watched_fetch(checker),
        ):
            result = await checker.check()

        pids = {item.product_id for item in result.new_deals}
        assert pids == {"E710-000"}, (
            "catch-up must include the in-stock deal but suppress the "
            "low-stock-only deal"
        )


class TestWatchedProductFetch:
    """Tests for fetching watched products that aren't in the sale catalogue."""

    @pytest.mark.asyncio
    async def test_watched_not_on_sale_is_fetched_separately(self, tmp_path: Path):
        """A watched product that isn't on sale should be fetched via fetch_products_by_ids."""
        config = AppConfig.model_validate({
            "filters": {
                "gender": ["men"],
                "min_sale_percentage": 40,
                "sizes": {"clothing": ["M"]},
                "watched_variants": [
                    {"id": "E777-001", "color": "09", "size": "002"},
                ],
            },
        })
        checker = SaleChecker(config, state_file=tmp_path / ".sv.json")

        sale_products = [_product(_raw("E001"))]
        watched_product = _product(_raw("E777-001", promo=None))

        with (
            patch.object(
                checker._client, "fetch_sale_products",
                new_callable=AsyncMock, return_value=sale_products,
            ),
            patch.object(
                checker._client, "fetch_products_by_ids",
                new_callable=AsyncMock, return_value=[watched_product],
            ) as mock_fetch_ids,
            noop_verify(checker),
        ):
            result = await checker.check()

        mock_fetch_ids.assert_awaited_once()
        ids_requested = mock_fetch_ids.call_args[0][0]
        assert "E777-001" in ids_requested

        pids = {d.product_id for d in result.matching_deals}
        assert "E777-001" in pids
        watched_item = next(d for d in result.matching_deals if d.product_id == "E777-001")
        assert watched_item.is_watched is True
        assert watched_item.discount_percentage == 0.0

    @pytest.mark.asyncio
    async def test_watched_already_on_sale_not_fetched_again(self, tmp_path: Path):
        """When a watched product is already in the sale results, skip fetch_products_by_ids."""
        config = AppConfig.model_validate({
            "filters": {
                "gender": ["men"],
                "min_sale_percentage": 40,
                "sizes": {"clothing": ["M"]},
                "watched_variants": [
                    {"id": "E001", "color": "09", "size": "002"},
                ],
            },
        })
        checker = SaleChecker(config, state_file=tmp_path / ".sv.json")

        sale_products = [_product(_raw("E001"))]

        with (
            patch.object(
                checker._client, "fetch_sale_products",
                new_callable=AsyncMock, return_value=sale_products,
            ),
            patch.object(
                checker._client, "fetch_products_by_ids",
                new_callable=AsyncMock, return_value=[],
            ) as mock_fetch_ids,
            noop_verify(checker),
        ):
            result = await checker.check()

        mock_fetch_ids.assert_not_awaited()
        assert len(result.matching_deals) == 1

    @pytest.mark.asyncio
    async def test_multiple_watched_variants_same_product_fetched_once(
        self, tmp_path: Path,
    ):
        """Two watched variants for the same product should trigger only one fetch."""
        config = AppConfig.model_validate({
            "filters": {
                "gender": ["men"],
                "min_sale_percentage": 40,
                "sizes": {"clothing": ["M"]},
                "watched_variants": [
                    {"id": "E777-001", "color": "09", "size": "002"},
                    {"id": "E777-001", "color": "15", "size": "003"},
                ],
            },
        })
        checker = SaleChecker(config, state_file=tmp_path / ".sv.json")

        watched_product = _product(_raw("E777-001", promo=None))

        with (
            patch.object(
                checker._client, "fetch_sale_products",
                new_callable=AsyncMock, return_value=[],
            ),
            patch.object(
                checker._client, "fetch_products_by_ids",
                new_callable=AsyncMock, return_value=[watched_product],
            ) as mock_fetch_ids,
            noop_verify(checker),
        ):
            result = await checker.check()

        ids_requested = mock_fetch_ids.call_args[0][0]
        assert ids_requested.count("E777-001") == 1
        assert result.total_products_scanned == 1, "watched extras count as scanned"
        assert result.total_on_sale == 0


class TestUnknownDiscountFiltering:
    """Tests for items where promo == base (limited countries like US/CA/JP/KR/SG)."""

    @pytest.fixture()
    def checker(self, sale_config: AppConfig) -> SaleChecker:
        return SaleChecker(sale_config)

    def test_unknown_discount_passes_through(self, checker: SaleChecker):
        """Items with promo == base pass filters, bypass min_percentage,
        and set has_known_discount=False."""
        products = [_product(_raw("E001", base=50, promo=50))]
        result = checker._apply_filters(products)
        assert len(result) == 1
        assert result[0].product_id == "E001"
        assert result[0].discount_percentage == 0
        assert result[0].has_known_discount is False

    def test_known_discount_has_known_discount_true(self, checker: SaleChecker):
        products = [_product(_raw("E001", base=100, promo=40))]
        result = checker._apply_filters(products)
        assert result[0].has_known_discount is True

    @pytest.mark.parametrize("raw_kwargs", [
        pytest.param(dict(base=50, promo=50, gender="WOMEN"), id="wrong_gender"),
        pytest.param(dict(base=50, promo=50, sizes=["XXS"]), id="wrong_size"),
    ])
    def test_unknown_discount_still_filtered(self, checker: SaleChecker, raw_kwargs):
        products = [_product(_raw("E001", **raw_kwargs))]
        result = checker._apply_filters(products)
        assert len(result) == 0

    def test_mixed_known_and_unknown(self, checker: SaleChecker):
        """Known-discount items still honour min_sale_percentage."""
        products = [
            _product(_raw("E001", base=100, promo=100)),  # unknown
            _product(_raw("E002", base=100, promo=80)),   # 20% — below 40% min
            _product(_raw("E003", base=100, promo=50)),   # 50% — passes
        ]
        result = checker._apply_filters(products)
        pids = {r.product_id for r in result}
        assert pids == {"E001", "E003"}

    def test_no_promo_watched_only_has_known_discount_true(self, checker: SaleChecker):
        """Watched-only items with promo=None have known pricing (no discount)."""
        products = [_product(_raw("E001", base=50, promo=None))]
        result = checker._apply_filters(products, sale_product_ids=set())
        assert len(result) == 1
        assert result[0].has_known_discount is True
        assert result[0].discount_percentage == 0

    def test_no_promo_sale_feed_has_known_discount_false(self, checker: SaleChecker):
        """Sale-feed items with promo=None show 'Sale' (unknown discount)."""
        products = [_product(_raw("E001", base=50, promo=None))]
        result = checker._apply_filters(products, sale_product_ids={"E001"})
        assert len(result) == 1
        assert result[0].has_known_discount is False


class TestVariantKeys:
    """Unit tests for SeenVariantStore.current_variant_keys."""

    @pytest.mark.parametrize("deal_kwargs,expected_keys", [
        pytest.param(
            dict(
                product_id="E001", discount_percentage=60,
                available_sizes=["M", "L"],
                product_urls=[
                    "https://www.uniqlo.com/de/de/products/E001/00?colorDisplayCode=09&sizeDisplayCode=004",
                    "https://www.uniqlo.com/de/de/products/E001/00?colorDisplayCode=09&sizeDisplayCode=005",
                ],
            ),
            {"E001:09:004:60", "E001:09:005:60"},
            id="extracts_keys_from_urls",
        ),
        pytest.param(
            dict(
                product_id="E001", discount_percentage=60,
                available_sizes=["M"],
                product_urls=[
                    "https://x.com/products/E001/00?colorDisplayCode=01&sizeDisplayCode=004",
                    "https://x.com/products/E001/00?colorDisplayCode=09&sizeDisplayCode=004",
                ],
            ),
            {"E001:01:004:60", "E001:09:004:60"},
            id="different_colors_same_size",
        ),
        pytest.param(
            dict(
                product_id="E001", discount_percentage=60,
                available_sizes=["M"], product_urls=[],
            ),
            {"E001:60"},
            id="fallback_no_urls",
        ),
        pytest.param(
            dict(
                product_id="E001", original_price=50, sale_price=50,
                discount_percentage=0, has_known_discount=False,
                available_sizes=["M"],
                product_urls=[
                    "https://x.com/products/E001/00?colorDisplayCode=09&sizeDisplayCode=004",
                ],
            ),
            {"E001:09:004:sale"},
            id="unknown_discount_with_url",
        ),
        pytest.param(
            dict(
                product_id="E001", original_price=50, sale_price=50,
                discount_percentage=0, has_known_discount=False,
                available_sizes=["M"], product_urls=[],
            ),
            {"E001:sale"},
            id="unknown_discount_fallback",
        ),
    ])
    def test_variant_keys(self, tmp_path: Path, deal_kwargs, expected_keys):
        store = SeenVariantStore(tmp_path / "state.json")
        assert store.current_variant_keys(sample_deal(**deal_kwargs)) == expected_keys


class TestLowStockSuppression:
    """The ``suppress_low_stock_alerts`` toggle omits low-stock variant keys.

    With the toggle on, low-stock variants stay *unseen* (absent from the
    seen-set), so future checks only add them back — and therefore fire a
    new-deal alert — once the quantity climbs above the threshold.
    """

    _URLS = [
        "https://x.com/products/E001/00?colorDisplayCode=09&sizeDisplayCode=004",
    ]
    _URLS_MULTI = [
        "https://x.com/products/E001/00?colorDisplayCode=09&sizeDisplayCode=004",
        "https://x.com/products/E001/00?colorDisplayCode=09&sizeDisplayCode=005",
    ]

    @staticmethod
    def _store(*, suppress: bool, threshold: int = 5) -> SeenVariantStore:
        return SeenVariantStore(
            Path("unused.json"),
            suppress_low_stock=suppress,
            low_stock_threshold=threshold,
        )

    def test_toggle_off_keys_unchanged(self):
        """Classic behaviour: low-stock variants still produce keys."""
        store = self._store(suppress=False, threshold=5)
        item = sample_deal(
            product_id="E001", discount_percentage=60,
            available_sizes=["M"], product_urls=self._URLS,
            stock_quantities=[3], stock_statuses=["IN_STOCK"],
        )
        assert store.current_variant_keys(item) == {"E001:09:004:60"}

    def test_toggle_on_suppresses_low_stock_key(self):
        """Low-stock variant must not appear in the key set."""
        store = self._store(suppress=True, threshold=5)
        item = sample_deal(
            product_id="E001", discount_percentage=60,
            available_sizes=["M"], product_urls=self._URLS,
            stock_quantities=[3], stock_statuses=["IN_STOCK"],
        )
        assert store.current_variant_keys(item) == set()

    def test_toggle_on_keeps_non_low_variants(self):
        """Only low-stock variants are filtered; healthy ones survive."""
        store = self._store(suppress=True, threshold=5)
        item = sample_deal(
            product_id="E001", discount_percentage=60,
            available_sizes=["M", "L"], product_urls=self._URLS_MULTI,
            stock_quantities=[3, 20], stock_statuses=["IN_STOCK", "IN_STOCK"],
        )
        assert store.current_variant_keys(item) == {"E001:09:005:60"}

    def test_toggle_on_respects_threshold_precedence(self):
        """API LOW_STOCK is ignored when user threshold is set."""
        store = self._store(suppress=True, threshold=5)
        item = sample_deal(
            product_id="E001", discount_percentage=60,
            available_sizes=["M"], product_urls=self._URLS,
            stock_quantities=[42], stock_statuses=["LOW_STOCK"],
        )
        # qty 42 > threshold 5 → not low → key kept.
        assert store.current_variant_keys(item) == {"E001:09:004:60"}

    def test_toggle_on_uses_api_fallback_when_threshold_zero(self):
        """Threshold 0 falls back to API flag for low-stock determination."""
        store = self._store(suppress=True, threshold=0)
        item = sample_deal(
            product_id="E001", discount_percentage=60,
            available_sizes=["M"], product_urls=self._URLS,
            stock_quantities=[42], stock_statuses=["LOW_STOCK"],
        )
        # API says low → key filtered out.
        assert store.current_variant_keys(item) == set()


class TestNewDealDedup:
    """End-to-end retrigger behaviour with and without the suppression toggle."""

    _URLS = [
        "https://x.com/products/E001/00?colorDisplayCode=09&sizeDisplayCode=004",
    ]

    def _cfg(self, *, suppress: bool, threshold: int) -> AppConfig:
        return AppConfig.model_validate({
            "notifications": {
                "notify_on": "new_deals",
                "suppress_low_stock_alerts": suppress,
                "low_stock_threshold": threshold,
            },
        })

    def _build_item(self, qty: int) -> object:
        return sample_deal(
            product_id="E001", discount_percentage=60,
            available_sizes=["M"], product_urls=self._URLS,
            stock_quantities=[qty], stock_statuses=["IN_STOCK"],
        )

    @staticmethod
    def _store(cfg: AppConfig, state_file: Path) -> SeenVariantStore:
        return SeenVariantStore(
            state_file,
            suppress_low_stock=cfg.notifications.suppress_low_stock_alerts,
            low_stock_threshold=cfg.notifications.low_stock_threshold,
        )

    def _run_check(
        self, cfg: AppConfig, item, state_file: Path,
    ) -> tuple[set[str], list[str]]:
        """Simulate one check cycle; return (new_seen_set, new_deal_keys)."""
        store = self._store(cfg, state_file)
        seen_before = store.load().variants
        keys = store.current_variant_keys(item)
        store.save(StateSnapshot(variants=keys))
        return keys, sorted(keys - seen_before)

    def test_qty_fluctuation_above_threshold_does_not_retrigger(
        self, tmp_path: Path,
    ):
        """20 -> 10 (both above 5): no alert either time."""
        cfg = self._cfg(suppress=False, threshold=5)
        state = tmp_path / ".seen.json"
        _, first = self._run_check(cfg, self._build_item(20), state)
        _, second = self._run_check(cfg, self._build_item(10), state)
        assert first, "first check must fire"
        assert second == [], "qty drop within normal stock must not retrigger"

    def test_oos_to_low_restock_suppressed_when_toggle_on(
        self, tmp_path: Path,
    ):
        """Item at 20 → OOS → restock at 2 (≤ threshold) must NOT alert."""
        cfg = self._cfg(suppress=True, threshold=5)
        state = tmp_path / ".seen.json"
        # First run: healthy qty → key saved.
        self._run_check(cfg, self._build_item(20), state)
        # OOS run: item missing from matching → keys for this item not in current.
        # We simulate by having an empty matching set: just clear state.
        self._store(cfg, state).save(StateSnapshot())
        # Restock at low level — toggle must suppress.
        _, new_keys = self._run_check(cfg, self._build_item(2), state)
        assert new_keys == [], "low-stock restock must be suppressed"

    def test_oos_to_low_restock_alerts_when_toggle_off(
        self, tmp_path: Path,
    ):
        """Same sequence without the toggle: user gets the classic restock alert."""
        cfg = self._cfg(suppress=False, threshold=5)
        state = tmp_path / ".seen.json"
        self._run_check(cfg, self._build_item(20), state)
        self._store(cfg, state).save(StateSnapshot())
        _, new_keys = self._run_check(cfg, self._build_item(2), state)
        assert new_keys, "without the toggle, any restock should retrigger"

    def test_low_restock_then_climb_fires_once_above_threshold(
        self, tmp_path: Path,
    ):
        """Toggle on: suppressed at 2, then alert fires when qty climbs to 20."""
        cfg = self._cfg(suppress=True, threshold=5)
        state = tmp_path / ".seen.json"
        # Restock at low level — no alert.
        _, low = self._run_check(cfg, self._build_item(2), state)
        assert low == []
        # Climb to healthy — alert fires.
        _, high = self._run_check(cfg, self._build_item(20), state)
        assert high, "alert must fire when qty climbs above the threshold"

    def test_first_seen_low_stock_is_suppressed(self, tmp_path: Path):
        """A brand-new item first spotted at low stock must not alert."""
        cfg = self._cfg(suppress=True, threshold=5)
        state = tmp_path / ".seen.json"
        _, new_keys = self._run_check(cfg, self._build_item(3), state)
        assert new_keys == []


class TestChangeClassification:
    """End-to-end coverage of per-variant change reasons.

    Uses ``notify_on: "new_deals"`` so each ``SaleChecker`` instance
    loads the prior state from disk and the diff path is exercised.
    """

    _URL_M = "https://x.com/products/E001/00?colorDisplayCode=09&sizeDisplayCode=004"
    _URL_L = "https://x.com/products/E001/00?colorDisplayCode=09&sizeDisplayCode=005"
    _URL_NAVY_M = "https://x.com/products/E001/00?colorDisplayCode=69&sizeDisplayCode=004"

    @staticmethod
    def _cfg(**overrides) -> AppConfig:
        notif = {"notify_on": "new_deals"}
        notif.update(overrides)
        return AppConfig.model_validate({"notifications": notif})

    @staticmethod
    def _item(
        *, discount: float = 40.0,
        sizes: list[str] | None = None,
        urls: list[str] | None = None,
        qtys: list[int] | None = None,
        statuses: list[str] | None = None,
    ):
        sizes = sizes or ["M"]
        urls = urls or [TestChangeClassification._URL_M]
        qtys = qtys or [10] * len(sizes)
        statuses = statuses or ["IN_STOCK"] * len(sizes)
        return sample_deal(
            product_id="E001",
            discount_percentage=discount,
            sale_price=100 * (1 - discount / 100),
            available_sizes=sizes,
            product_urls=urls,
            stock_quantities=qtys,
            stock_statuses=statuses,
        )

    async def _run(self, cfg: AppConfig, item, state_file: Path):
        checker = SaleChecker(cfg, state_file=state_file)
        with (
            patch.object(
                checker, "_apply_filters", return_value=[item],
            ),
            patch.object(
                checker._client, "fetch_sale_products",
                new_callable=AsyncMock, return_value=[],
            ),
            noop_verify(checker),
            noop_watched_fetch(checker),
        ):
            return await checker.check()

    @pytest.mark.asyncio
    async def test_first_run_tags_new(self, tmp_path: Path):
        result = await self._run(
            self._cfg(), self._item(discount=40), tmp_path / "s.json",
        )
        assert len(result.new_deals) == 1
        assert result.new_deals[0].variant_changes == [[ChangeReason.NEW]]

    @pytest.mark.asyncio
    async def test_legacy_state_file_loads_without_false_new(
        self, tmp_path: Path,
    ):
        """Old-format state file (just ``variants``) must not trigger NEW."""
        state = tmp_path / "s.json"
        state.write_text(
            json.dumps({"variants": ["E001:09:004:40"]}) + "\n",
            encoding="utf-8",
        )
        result = await self._run(self._cfg(), self._item(discount=40), state)
        assert result.new_deals == []

    @pytest.mark.asyncio
    async def test_price_drop_tagged_and_notifies(self, tmp_path: Path):
        state = tmp_path / "s.json"
        await self._run(self._cfg(), self._item(discount=20), state)
        result = await self._run(self._cfg(), self._item(discount=50), state)
        assert len(result.new_deals) == 1
        deal = result.new_deals[0]
        assert ChangeReason.PRICE_DROP in deal.variant_changes[0]
        assert deal.previous_discount == 20.0

    @pytest.mark.asyncio
    async def test_price_rise_tag_only_not_notified(self, tmp_path: Path):
        """A bare PRICE_RISE must NOT add the item to new_deals."""
        state = tmp_path / "s.json"
        await self._run(self._cfg(), self._item(discount=50), state)
        result = await self._run(self._cfg(), self._item(discount=30), state)
        assert result.new_deals == []
        # The matching item still exists and carries the tag.
        deal = result.matching_deals[0]
        assert ChangeReason.PRICE_RISE in deal.variant_changes[0]

    @pytest.mark.asyncio
    async def test_restocked_after_disappear(self, tmp_path: Path):
        """present -> absent (auto-OOS) -> present again -> RESTOCKED."""
        state = tmp_path / "s.json"
        cfg = self._cfg(
            alert_reasons=["new", "new_variant", "restocked", "price_drop"],
        )
        await self._run(cfg, self._item(discount=40), state)
        # Run with no matching items: variant disappears -> auto-OOS write.
        checker = SaleChecker(cfg, state_file=state)
        with (
            patch.object(checker, "_apply_filters", return_value=[]),
            patch.object(
                checker._client, "fetch_sale_products",
                new_callable=AsyncMock, return_value=[],
            ),
            noop_verify(checker),
            noop_watched_fetch(checker),
        ):
            await checker.check()
        # Reappears -> RESTOCKED.
        result = await self._run(cfg, self._item(discount=40), state)
        assert len(result.new_deals) == 1
        assert ChangeReason.RESTOCKED in result.new_deals[0].variant_changes[0]

    @pytest.mark.asyncio
    async def test_failed_listing_page_does_not_fake_a_restock(self, tmp_path: Path):
        """A variant missing only because its listing page failed keeps its stock level."""
        state = tmp_path / "s.json"
        cfg = self._cfg(alert_reasons=["new", "new_variant", "restocked", "price_drop"])
        await self._run(cfg, self._item(discount=40), state)
        checker = SaleChecker(cfg, state_file=state)

        async def failed_listing() -> list[UniqloProduct]:
            checker._client.failed_listing_pages += 1
            return []

        with (
            patch.object(checker, "_apply_filters", return_value=[]),
            patch.object(checker._client, "fetch_sale_products", side_effect=failed_listing),
            noop_verify(checker),
            noop_watched_fetch(checker),
        ):
            await checker.check()

        result = await self._run(cfg, self._item(discount=40), state)
        assert result.new_deals == []
        assert result.matching_deals[0].variant_changes == [[]]

    @pytest.mark.asyncio
    async def test_low_to_healthy_transition_is_restocked(self, tmp_path: Path):
        state = tmp_path / "s.json"
        cfg = self._cfg(
            low_stock_threshold=5,
            alert_reasons=["new", "new_variant", "restocked", "price_drop"],
        )
        await self._run(cfg, self._item(discount=40, qtys=[2]), state)
        result = await self._run(cfg, self._item(discount=40, qtys=[20]), state)
        assert ChangeReason.RESTOCKED in result.new_deals[0].variant_changes[0]

    @pytest.mark.asyncio
    async def test_disabled_restock_reason_does_not_notify(self, tmp_path: Path):
        state = tmp_path / "s.json"
        cfg = self._cfg(alert_reasons=["new", "new_variant", "price_drop"])
        await self._run(cfg, self._item(discount=40), state)
        # Run with no matching items: variant disappears -> auto-OOS write.
        checker = SaleChecker(cfg, state_file=state)
        with (
            patch.object(checker, "_apply_filters", return_value=[]),
            patch.object(
                checker._client, "fetch_sale_products",
                new_callable=AsyncMock, return_value=[],
            ),
            noop_verify(checker),
            noop_watched_fetch(checker),
        ):
            await checker.check()

        result = await self._run(cfg, self._item(discount=40), state)
        assert result.new_deals == []
        assert ChangeReason.RESTOCKED in result.matching_deals[0].variant_changes[0]

    @pytest.mark.asyncio
    async def test_price_rise_can_notify_when_enabled(self, tmp_path: Path):
        state = tmp_path / "s.json"
        cfg = self._cfg(alert_reasons=["price_rise"])
        await self._run(cfg, self._item(discount=50), state)
        result = await self._run(cfg, self._item(discount=30), state)
        assert len(result.new_deals) == 1
        assert ChangeReason.PRICE_RISE in result.new_deals[0].variant_changes[0]

    @pytest.mark.asyncio
    async def test_new_variant_tagged_only_on_added_variant(
        self, tmp_path: Path,
    ):
        state = tmp_path / "s.json"
        await self._run(
            self._cfg(),
            self._item(discount=40, sizes=["M"], urls=[self._URL_M]),
            state,
        )
        result = await self._run(
            self._cfg(),
            self._item(
                discount=40,
                sizes=["M", "L"],
                urls=[self._URL_M, self._URL_L],
                qtys=[10, 10],
                statuses=["IN_STOCK", "IN_STOCK"],
            ),
            state,
        )
        assert len(result.new_deals) == 1
        deal = result.new_deals[0]
        assert deal.variant_changes[0] == []  # M was already seen
        assert ChangeReason.NEW_VARIANT in deal.variant_changes[1]

    @pytest.mark.asyncio
    async def test_ttl_prunes_only_disappeared_variants(
        self, tmp_path: Path,
    ):
        """A 31-day-old observed variant is kept; an oos one is dropped."""
        state = tmp_path / "s.json"
        old_ts = (datetime.now(UTC) - timedelta(days=31)).isoformat()
        state.write_text(
            json.dumps({
                "variants": ["E001:09:004:40", "E999:01:001:30"],
                "stock_buckets": {
                    "E001:09:004": "in",   # observed, ancient — must be kept
                    "E999:01:001": "oos",  # disappeared, ancient — must drop
                },
                "last_seen": {
                    "E001:09:004": old_ts,
                    "E999:01:001": old_ts,
                },
            }) + "\n",
            encoding="utf-8",
        )
        cfg = self._cfg(state_retention_days=30)
        await self._run(cfg, self._item(discount=40), state)
        data = json.loads(state.read_text(encoding="utf-8"))
        assert "E001:09:004" in data["stock_buckets"], (
            "observed variants must NOT be pruned regardless of age"
        )
        assert "E999:01:001" not in data["stock_buckets"], (
            "oos variants older than the TTL must be pruned"
        )
        assert "E999:01:001:30" not in data["variants"]

    @pytest.mark.asyncio
    async def test_failed_stock_lookup_does_not_fake_a_restock(self, tmp_path: Path):
        """Unknown stock keeps the recorded bucket instead of marking the variant OOS."""
        state = tmp_path / "s.json"
        cfg = self._cfg(alert_reasons=["new", "new_variant", "restocked", "price_drop"])
        await self._run(cfg, self._item(discount=40), state)
        unknown_stock = sample_deal(
            product_id="E001", discount_percentage=40, sale_price=60,
            available_sizes=["M"], product_urls=[self._URL_M],
        )
        await self._run(cfg, unknown_stock, state)
        assert json.loads(state.read_text(encoding="utf-8"))["stock_buckets"] == {
            "E001:09:004": "in",
        }

        result = await self._run(cfg, self._item(discount=40), state)
        assert result.new_deals == []
        assert ChangeReason.RESTOCKED not in result.matching_deals[0].variant_changes[0]


class TestStockBucket:
    @pytest.mark.parametrize("qty,status,threshold,expected", [
        (5, "IN_STOCK", 3, "in"),
        (2, "IN_STOCK", 3, "low"),
        (0, "IN_STOCK", 3, "in"),
        (0, "LOW_STOCK", 0, "low"),
        (99, "LOW_STOCK", 3, "in"),
        (0, "STOCK_OUT", 3, "oos"),
        (0, "", 3, None),
    ], ids=[
        "healthy",
        "below_threshold",
        "in_stock_without_quantity",
        "api_low_flag_when_threshold_disabled",
        "user_threshold_overrides_api_flag",
        "stock_out",
        "unknown",
    ])
    def test_stock_bucket(self, qty, status, threshold, expected):
        assert stock_bucket(qty, status, threshold) == expected


class TestStateFileFailures:
    @staticmethod
    async def _check(checker: SaleChecker) -> SaleCheckResult:
        with (
            patch.object(
                checker._client, "fetch_sale_products",
                new_callable=AsyncMock, return_value=[_product(_raw("E001"))],
            ),
            noop_verify(checker),
            noop_watched_fetch(checker),
        ):
            return await checker.check()

    @staticmethod
    def _checker(config: AppConfig, state_file: Path) -> SaleChecker:
        config.notifications.notify_on = "new_deals"
        return SaleChecker(config, state_file=state_file)

    @pytest.mark.asyncio
    async def test_unwritable_state_file_keeps_state_in_memory(
        self, sale_config: AppConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ):
        """If the state file can't be written, deals are not re-sent every check."""

        def unwritable(self: SeenVariantStore, snapshot: StateSnapshot) -> None:
            raise PermissionError("read-only volume")

        monkeypatch.setattr(SeenVariantStore, "save", unwritable)
        checker = self._checker(sale_config, tmp_path / "state.json")

        first = await self._check(checker)
        second = await self._check(checker)

        assert len(first.new_deals) == 1
        assert second.new_deals == []

    @pytest.mark.asyncio
    async def test_unreadable_state_file_falls_back_to_the_previous_check(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """A read error mid-run must not re-send every deal as new."""
        state_file = tmp_path / "state.json"
        checker = self._checker(sale_config, state_file)
        await self._check(checker)

        state_file.unlink()
        state_file.mkdir()  # reading (or writing) a directory fails
        second = await self._check(checker)

        assert second.new_deals == []

    @pytest.mark.asyncio
    async def test_corrupt_state_file_falls_back_to_the_previous_check(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        state_file = tmp_path / "state.json"
        checker = self._checker(sale_config, state_file)
        first = await self._check(checker)

        state_file.write_text("{ truncated", encoding="utf-8")
        second = await self._check(checker)

        assert second.new_deals == []
        repaired = json.loads(state_file.read_text(encoding="utf-8"))
        assert repaired["variants"] == sorted(
            checker._state.current_variant_keys(first.matching_deals[0]),
        )

    @pytest.mark.asyncio
    async def test_unreadable_state_file_on_the_first_check_fails_it(
        self, sale_config: AppConfig, tmp_path: Path,
    ):
        """Diffing against nothing would re-send every deal and overwrite the history."""
        state_file = tmp_path / "state.json"
        state_file.mkdir()
        checker = self._checker(sale_config, state_file)

        with pytest.raises(StateFileError, match="Cannot read state file"):
            await self._check(checker)
        assert checker.last_result is None

    @pytest.mark.parametrize("content", [
        pytest.param("[1, 2]", id="not_a_mapping"),
        pytest.param('{"stock_buckets": [1]}', id="wrong_sidecar_type"),
        pytest.param(b"\xff\xfe\x00", id="not_utf8"),
    ])
    def test_invalid_state_content_is_reported_as_corrupt(
        self, tmp_path: Path, content: str | bytes,
    ):
        state_file = tmp_path / "state.json"
        if isinstance(content, bytes):
            state_file.write_bytes(content)
        else:
            state_file.write_text(content, encoding="utf-8")
        with pytest.raises(CorruptStateError):
            SeenVariantStore(state_file).load()


class TestEntriesWithoutProductId:
    """An empty product ID would prefix-match every product; such entries are skipped."""

    def test_watched_entry_without_id_watches_nothing(self):
        config = AppConfig.model_validate({
            "filters": {
                "gender": ["men"],
                "min_sale_percentage": 40,
                "watched_variants": [{"url": "https://www.uniqlo.com/de/de/feature/sale/men"}],
            },
        })
        result = SaleChecker(config)._apply_filters([_product(_raw("E001", promo=90))])
        assert result == [], "a 10%-off product must not be treated as watched"

    def test_ignored_entry_without_id_ignores_nothing(self):
        config = AppConfig.model_validate({
            "filters": {
                "gender": ["men"],
                "min_sale_percentage": 40,
                "ignored_products": [{"name": "forgot the id"}],
            },
        })
        result = SaleChecker(config)._apply_filters([_product(_raw("E001"))])
        assert [item.product_id for item in result] == ["E001"]
