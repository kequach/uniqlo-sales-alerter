"""Tests for config loading and validation."""

from __future__ import annotations

import textwrap
from datetime import time
from pathlib import Path
from typing import Any, ClassVar, get_args

import pytest
from pydantic import ValidationError

from uniqlo_sales_alerter.config import (
    _COUNTRY_CAPABILITIES,
    SUPPORTED_COUNTRIES,
    AppConfig,
    ConfigWriteError,
    ListingSource,
    QuietHoursConfig,
    SizeFilters,
    WatchedVariant,
    _coerce,
    _config_from_env,
    _deep_merge,
    config_path,
    load_config,
    parse_uniqlo_url,
    save_config,
)

_WATCH_URL = (
    "https://www.uniqlo.com/de/de/products/E483045-000/00"
    "?colorDisplayCode=70&sizeDisplayCode=003"
)
_SHIPPED_CONFIG = Path(__file__).resolve().parents[1] / "config.yaml"


def _comment_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.lstrip().startswith("#")]


class TestAppConfig:
    def test_defaults(self):
        cfg = AppConfig()
        assert cfg.country_code == "de"
        assert cfg.lang_code == "de"
        assert cfg.base_url == "https://www.uniqlo.com/de/api/commerce/v5/de/products"
        assert cfg.client_id == "uq.de.web-spa"
        assert cfg.filters.min_sale_percentage == 50.0

    def test_uk_country(self):
        cfg = AppConfig.model_validate({"uniqlo": {"country": "uk/en"}})
        assert cfg.country_code == "uk"
        assert cfg.lang_code == "en"
        assert cfg.client_id == "uq.gb.web-spa"
        assert "uk/api/commerce/v5/en" in cfg.base_url

    def test_gender_normalised_to_upper(self):
        cfg = AppConfig.model_validate({"filters": {"gender": ["men", "Women"]}})
        assert cfg.filters.gender == ["MEN", "WOMEN"]

    def test_product_page_base(self):
        cfg = AppConfig.model_validate({"uniqlo": {"country": "fr/fr"}})
        assert cfg.product_page_base == "https://www.uniqlo.com/fr/fr/products"

    def test_size_filters_shoes_and_one_size(self):
        cfg = AppConfig.model_validate({
            "filters": {
                "sizes": {
                    "shoes": ["42", "42.5"],
                    "one_size": True,
                },
            },
        })
        assert cfg.filters.sizes.shoes == ["42", "42.5"]
        assert cfg.filters.sizes.one_size is True

    def test_size_filters_one_size_defaults_false(self):
        cfg = AppConfig()
        assert cfg.filters.sizes.one_size is False
        assert cfg.filters.sizes.shoes == []

    def test_sale_paths_default_empty(self):
        cfg = AppConfig()
        assert cfg.uniqlo.sale_paths == []

    def test_sale_paths_configured(self):
        cfg = AppConfig.model_validate({
            "uniqlo": {"country": "sg/en", "sale_paths": ["5855", "5856"]},
        })
        assert cfg.uniqlo.sale_paths == ["5855", "5856"]

    def test_low_stock_defaults(self):
        """Defaults preserve existing behaviour — suppression off, threshold 3."""
        cfg = AppConfig()
        assert cfg.notifications.low_stock_threshold == 3
        assert cfg.notifications.suppress_low_stock_alerts is False
        assert cfg.notifications.alert_reasons == [
            "new",
            "new_variant",
            "price_drop",
        ]

    def test_low_stock_configured(self):
        cfg = AppConfig.model_validate({
            "notifications": {
                "low_stock_threshold": 10,
                "suppress_low_stock_alerts": True,
            },
        })
        assert cfg.notifications.low_stock_threshold == 10
        assert cfg.notifications.suppress_low_stock_alerts is True

    def test_low_stock_threshold_rejects_negative(self):
        with pytest.raises(ValueError):
            AppConfig.model_validate({
                "notifications": {"low_stock_threshold": -1},
            })

    def test_alert_reasons_configured_and_normalised(self):
        cfg = AppConfig.model_validate({
            "notifications": {
                "alert_reasons": [
                    "NEW",
                    "new variant",
                    "restocked",
                    "price-drop",
                    "price_rise",
                    "NEW",
                ],
            },
        })
        assert cfg.notifications.alert_reasons == [
            "new",
            "new_variant",
            "restocked",
            "price_drop",
            "price_rise",
        ]

    def test_alert_reasons_reject_unknown(self):
        with pytest.raises(ValueError):
            AppConfig.model_validate({
                "notifications": {"alert_reasons": ["discount_changed"]},
            })

    def test_ignored_keywords_default(self):
        cfg = AppConfig()
        assert cfg.filters.ignored_keywords == []

    def test_ignored_keywords_configured(self):
        cfg = AppConfig.model_validate({
            "filters": {"ignored_keywords": ["oxford hemd", "oversized"]},
        })
        assert cfg.filters.ignored_keywords == ["oxford hemd", "oversized"]


class TestCountryCapabilities:
    @pytest.mark.parametrize("country", ["ph/en", "th/en"])
    def test_former_v3_countries_use_v5_discount_and_limited_offer(self, country):
        caps = AppConfig.model_validate({"uniqlo": {"country": country}}).capabilities
        assert caps.listing_sources == ("v5_disc", "v5_ltd")
        assert caps.is_limited is False

    def test_supported_countries_match_registry(self):
        path_codes = {path.split("/")[0] for path in SUPPORTED_COUNTRIES}
        assert path_codes == set(_COUNTRY_CAPABILITIES)

    def test_registry_only_uses_known_listing_sources(self):
        known = set(get_args(ListingSource))
        for code, caps in _COUNTRY_CAPABILITIES.items():
            assert set(caps.listing_sources) <= known, code

    def test_unknown_country_falls_back_to_default(self):
        caps = AppConfig.model_validate({"uniqlo": {"country": "zz/en"}}).capabilities
        assert caps.listing_sources == ("v5_disc",)


class TestLoadConfig:
    def test_load_from_yaml(self, tmp_path: Path):
        yaml_content = textwrap.dedent("""\
            uniqlo:
              country: "uk/en"
              check_interval_minutes: 15
            filters:
              gender:
                - women
              min_sale_percentage: 30
        """)
        config_file = tmp_path / "config.yaml"
        config_file.write_text(yaml_content)
        cfg = load_config(config_file)

        assert cfg.country_code == "uk"
        assert cfg.uniqlo.check_interval_minutes == 15
        assert cfg.filters.gender == ["WOMEN"]
        assert cfg.filters.min_sale_percentage == 30.0

    def test_env_var_resolution(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("MY_TOKEN", "secret123")
        yaml_content = textwrap.dedent("""\
            notifications:
              channels:
                telegram:
                  enabled: true
                  bot_token: "${MY_TOKEN}"
                  chat_id: "12345"
        """)
        config_file = tmp_path / "config.yaml"
        config_file.write_text(yaml_content)
        cfg = load_config(config_file)

        assert cfg.notifications.channels.telegram.bot_token == "secret123"
        assert cfg.notifications.channels.telegram.chat_id == "12345"

    def test_missing_file_returns_defaults(self, tmp_path: Path):
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.country_code == "de"

    def test_empty_file_returns_defaults(self, tmp_path: Path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text("")
        cfg = load_config(config_file)
        assert cfg.country_code == "de"


class TestCoerce:
    @pytest.mark.parametrize("value,type_name,expected", [
        ("hello", "str", "hello"),
        ("42", "int", 42),
        ("30.5", "float", 30.5),
        ("S, M, L", "list", ["S", "M", "L"]),
        ("men", "list", ["men"]),
        ("", "list", []),
    ])
    def test_coerce(self, value, type_name, expected):
        assert _coerce(value, type_name) == expected

    def test_coerce_bool_true(self):
        for val in ("1", "true", "True", "TRUE", "yes", "YES"):
            assert _coerce(val, "bool") is True

    def test_coerce_bool_false(self):
        for val in ("0", "false", "no", "other"):
            assert _coerce(val, "bool") is False


class TestDeepMerge:
    @pytest.mark.parametrize("base,override,expected", [
        pytest.param({"a": 1}, {"b": 2}, {"a": 1, "b": 2}, id="flat"),
        pytest.param({"a": 1}, {"a": 2}, {"a": 2}, id="override"),
        pytest.param(
            {"a": {"x": 1, "y": 2}}, {"a": {"y": 3, "z": 4}},
            {"a": {"x": 1, "y": 3, "z": 4}}, id="nested",
        ),
        pytest.param({"a": [1]}, {"a": [2, 3]}, {"a": [2, 3]}, id="non_dict_override"),
    ])
    def test_deep_merge(self, base, override, expected):
        assert _deep_merge(base, override) == expected


class TestConfigFromEnv:
    def test_picks_up_set_vars(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("UNIQLO_COUNTRY", "uk/en")
        monkeypatch.setenv("FILTER_MIN_SALE_PERCENTAGE", "25")
        result = _config_from_env()
        assert result["uniqlo"]["country"] == "uk/en"
        assert result["filters"]["min_sale_percentage"] == 25.0

    def test_ignores_unset_vars(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("UNIQLO_COUNTRY", raising=False)
        result = _config_from_env()
        assert "uniqlo" not in result or "country" not in result.get("uniqlo", {})

    def test_list_var(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("FILTER_GENDER", "men,women,unisex")
        result = _config_from_env()
        assert result["filters"]["gender"] == ["men", "women", "unisex"]

    def test_nested_sizes(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("FILTER_SIZES_CLOTHING", "S,M,L")
        monkeypatch.setenv("FILTER_SIZES_ONE_SIZE", "true")
        result = _config_from_env()
        assert result["filters"]["sizes"]["clothing"] == ["S", "M", "L"]
        assert result["filters"]["sizes"]["one_size"] is True

    def test_telegram_vars(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("TELEGRAM_ENABLED", "true")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok123")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "456")
        result = _config_from_env()
        tg = result["notifications"]["channels"]["telegram"]
        assert tg["enabled"] is True
        assert tg["bot_token"] == "tok123"
        assert tg["chat_id"] == "456"

    def test_smtp_vars(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("SMTP_HOST", "mail.example.com")
        monkeypatch.setenv("SMTP_PORT", "465")
        monkeypatch.setenv("SMTP_TO", "a@b.com,c@d.com")
        result = _config_from_env()
        email = result["notifications"]["channels"]["email"]
        assert email["smtp_host"] == "mail.example.com"
        assert email["smtp_port"] == 465
        assert email["to_addresses"] == ["a@b.com", "c@d.com"]

    def test_low_stock_vars(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("NOTIFY_LOW_STOCK_THRESHOLD", "7")
        monkeypatch.setenv("NOTIFY_SUPPRESS_LOW_STOCK_ALERTS", "true")
        monkeypatch.setenv("NOTIFY_ALERT_REASONS", "new,restocked,price_rise")
        result = _config_from_env()
        assert result["notifications"]["low_stock_threshold"] == 7
        assert result["notifications"]["suppress_low_stock_alerts"] is True
        assert result["notifications"]["alert_reasons"] == [
            "new",
            "restocked",
            "price_rise",
        ]


class TestLoadConfigEnvVars:
    """Integration tests for load_config with env-var-only and hybrid modes."""

    def test_env_only_no_yaml(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("UNIQLO_COUNTRY", "us/en")
        monkeypatch.setenv("FILTER_GENDER", "men")
        monkeypatch.setenv("FILTER_MIN_SALE_PERCENTAGE", "20")
        cfg = load_config(tmp_path / "nonexistent.yaml")
        assert cfg.country_code == "us"
        assert cfg.filters.gender == ["MEN"]
        assert cfg.filters.min_sale_percentage == 20.0

    def test_env_overrides_yaml(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        yaml_content = textwrap.dedent("""\
            uniqlo:
              country: "de/de"
            filters:
              min_sale_percentage: 50
        """)
        config_file = tmp_path / "config.yaml"
        config_file.write_text(yaml_content)
        monkeypatch.setenv("UNIQLO_COUNTRY", "fr/fr")
        cfg = load_config(config_file)
        assert cfg.country_code == "fr"
        assert cfg.filters.min_sale_percentage == 50.0

    def test_env_merges_with_yaml(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        yaml_content = textwrap.dedent("""\
            uniqlo:
              country: "de/de"
              check_interval_minutes: 60
        """)
        config_file = tmp_path / "config.yaml"
        config_file.write_text(yaml_content)
        monkeypatch.setenv("TELEGRAM_ENABLED", "true")
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
        cfg = load_config(config_file)
        assert cfg.country_code == "de"
        assert cfg.uniqlo.check_interval_minutes == 60
        assert cfg.notifications.channels.telegram.enabled is True
        assert cfg.notifications.channels.telegram.bot_token == "tok"


class TestParseUniqloUrl:
    @pytest.mark.parametrize("url,expected", [
        pytest.param(
            _WATCH_URL,
            {"id": "E483045-000", "price_group": "00", "color": "70", "size": "003"},
            id="display_code_style",
        ),
        pytest.param(
            "https://www.uniqlo.com/ph/en/products/E465185-000"
            "?colorCode=COL09&sizeCode=SMA003",
            {"id": "E465185-000", "price_group": "00", "color": "09", "size": "003"},
            id="legacy_code_style",
        ),
        pytest.param(
            "https://www.uniqlo.com/de/de/products/E100000-000/01?colorDisplayCode=09",
            {"id": "E100000-000", "price_group": "01", "color": "09", "size": ""},
            id="price_group_without_size",
        ),
        pytest.param(
            "https://www.uniqlo.com/de/de/feature/sale/men",
            {"id": "", "price_group": "00", "color": "", "size": ""},
            id="not_a_product_url",
        ),
    ])
    def test_parse(self, url, expected):
        assert parse_uniqlo_url(url) == expected


class TestWatchedAndIgnoredEntries:
    def test_watched_url_fills_variant_fields(self):
        cfg = AppConfig.model_validate({"filters": {"watched_variants": [{"url": _WATCH_URL}]}})
        variant = cfg.filters.watched_variants[0]
        assert (variant.id, variant.price_group, variant.color, variant.size) == (
            "E483045-000", "00", "70", "003",
        )

    def test_legacy_watched_urls_migrate_to_variants(self):
        cfg = AppConfig.model_validate({"filters": {"watched_urls": [_WATCH_URL]}})
        assert [variant.id for variant in cfg.filters.watched_variants] == ["E483045-000"]
        assert "watched_urls" not in cfg.model_dump()["filters"]

    def test_legacy_watched_urls_skip_variants_already_watched(self):
        cfg = AppConfig.model_validate({"filters": {
            "watched_variants": [{"url": _WATCH_URL}],
            "watched_urls": [_WATCH_URL, _WATCH_URL],
        }})
        assert len(cfg.filters.watched_variants) == 1

    def test_ignored_product_id_shorthand(self):
        cfg = AppConfig.model_validate({"filters": {"ignored_products": ["E100000-000"]}})
        assert cfg.filters.ignored_products[0].id == "E100000-000"

    def test_ignored_product_id_from_url(self):
        cfg = AppConfig.model_validate({"filters": {"ignored_products": [{"url": _WATCH_URL}]}})
        assert cfg.filters.ignored_products[0].id == "E483045-000"


class TestScheduledChecks:
    @pytest.mark.parametrize("raw,expected", [
        pytest.param([480], ["08:00"], id="yaml_sexagesimal_int"),
        pytest.param(["12:00", " 18:30 "], ["12:00", "18:30"], id="strings_trimmed"),
        pytest.param(["", "07:15"], ["07:15"], id="blank_skipped"),
        pytest.param(["8:00", "08:00", "18:30"], ["08:00", "18:30"], id="padded_and_deduped"),
    ])
    def test_normalised(self, raw, expected):
        cfg = AppConfig.model_validate({"uniqlo": {"scheduled_checks": raw}})
        assert cfg.uniqlo.scheduled_checks == expected

    @pytest.mark.parametrize("raw", [["25:00"], ["noon"], [1500]])
    def test_invalid_rejected(self, raw):
        with pytest.raises(ValidationError):
            AppConfig.model_validate({"uniqlo": {"scheduled_checks": raw}})

    def test_unquoted_yaml_time_is_loaded_as_hh_mm(self, tmp_path: Path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text('uniqlo:\n  scheduled_checks: [8:00, "18:00"]\n')
        cfg = load_config(config_file, apply_env_overrides=False)
        assert cfg.uniqlo.scheduled_checks == ["08:00", "18:00"]


class TestQuietHoursValidation:
    @pytest.mark.parametrize("field", ["start", "end"])
    def test_invalid_time_rejected(self, field):
        with pytest.raises(ValidationError):
            AppConfig.model_validate({"quiet_hours": {field: "1am"}})

    def test_unquoted_yaml_times_are_accepted(self, tmp_path: Path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text("quiet_hours:\n  start: 1:00\n  end: 7:30\n")
        quiet = load_config(config_file, apply_env_overrides=False).quiet_hours
        assert (quiet.start, quiet.end) == ("01:00", "07:30")


class TestQuietHoursIsActive:
    @pytest.mark.parametrize("start,end,moment,expected", [
        pytest.param("01:00", "08:00", time(3, 0), True, id="inside"),
        pytest.param("01:00", "08:00", time(8, 0), False, id="end_is_exclusive"),
        pytest.param("01:00", "08:00", time(0, 59), False, id="before_start"),
        pytest.param("23:00", "06:00", time(23, 30), True, id="wraps_midnight_late"),
        pytest.param("23:00", "06:00", time(5, 59), True, id="wraps_midnight_early"),
        pytest.param("23:00", "06:00", time(12, 0), False, id="wraps_midnight_outside"),
    ])
    def test_window(self, start, end, moment, expected):
        quiet = QuietHoursConfig(enabled=True, start=start, end=end)
        assert quiet.is_active(moment) is expected

    def test_disabled_is_never_active(self):
        assert QuietHoursConfig(enabled=False).is_active(time(3, 0)) is False


class TestSaveConfig:
    def test_round_trip(self, tmp_path: Path):
        cfg = AppConfig.model_validate({
            "uniqlo": {"country": "uk/en", "scheduled_checks": ["08:00"]},
            "filters": {
                "gender": ["women"],
                "sizes": {"clothing": ["M"], "shoes": ["42.5"]},
                "watched_variants": [{"url": _WATCH_URL, "name": "Satin Rock"}],
                "ignored_products": [{"id": "E100000-000"}],
                "ignored_keywords": ["oxford"],
            },
            "notifications": {"alert_reasons": ["new", "restocked"]},
        })
        path = tmp_path / "config.yaml"
        save_config(cfg, path)
        assert load_config(path, apply_env_overrides=False).model_dump() == cfg.model_dump()

    def test_preserves_comments_around_replaced_lists(self, tmp_path: Path):
        path = tmp_path / "config.yaml"
        path.write_text(textwrap.dedent("""\
            # Top-level comment
            uniqlo:
              # Country comment
              country: "de/de"
            filters:
              # Watched comment
              watched_variants:
              - id: E100000-000
                color: '09'
                size: '003'

              # Ignored comment
              ignored_products: []

              # Keywords comment
              ignored_keywords:
              - oxford

            # Server comment
            server_url: ""
        """), encoding="utf-8")

        cfg = load_config(path, apply_env_overrides=False)
        cfg.filters.watched_variants.append(
            WatchedVariant(id="E200000-000", color="01", size="004"),
        )
        cfg.filters.ignored_keywords.append("hemd")
        save_config(cfg, path)

        text = path.read_text(encoding="utf-8")
        for comment in (
            "# Top-level comment", "# Country comment", "# Watched comment",
            "# Ignored comment", "# Keywords comment", "# Server comment",
        ):
            assert comment in text, f"{comment!r} was dropped on save"
        reloaded = load_config(path, apply_env_overrides=False)
        assert [variant.id for variant in reloaded.filters.watched_variants] == [
            "E100000-000", "E200000-000",
        ]
        assert reloaded.filters.ignored_keywords == ["oxford", "hemd"]

    def test_legacy_watched_urls_key_not_written(self, tmp_path: Path):
        path = tmp_path / "config.yaml"
        save_config(AppConfig.model_validate({"filters": {"watched_urls": [_WATCH_URL]}}), path)
        assert "watched_urls" not in path.read_text(encoding="utf-8")

    _LEGACY_SHAPES: ClassVar[dict[str, str]] = {
        "block": f"  watched_urls:\n  - {_WATCH_URL}\n",
        "eol_comment": f"  watched_urls:  # legacy\n  - {_WATCH_URL}\n",
        "comment_under_key": f"  watched_urls:\n  # legacy list\n  - {_WATCH_URL}\n",
    }

    @pytest.mark.parametrize("shape", list(_LEGACY_SHAPES))
    @pytest.mark.parametrize("before,after", [
        pytest.param("", "\n  # Keywords comment\n  ignored_keywords: []\n", id="first_key"),
        pytest.param(
            "  gender:\n  - men\n", "\n  # Keywords comment\n  ignored_keywords: []\n",
            id="middle_key",
        ),
        pytest.param("  gender:\n  - men\n", "", id="last_key"),
    ])
    def test_legacy_watched_urls_key_is_migrated_once(
        self, tmp_path: Path, before: str, after: str, shape: str,
    ):
        """The legacy key leaves the file on the first save, so an unwatch sticks."""
        path = tmp_path / "config.yaml"
        text = (
            f"filters:\n{before}{self._LEGACY_SHAPES[shape]}{after}"
            "\n# Server comment\nserver_url: ''\n"
        )
        path.write_text(text, encoding="utf-8")

        save_config(load_config(path, apply_env_overrides=False), path)  # as on startup
        saved = path.read_text(encoding="utf-8")
        assert "watched_urls" not in saved
        assert ("# Keywords comment" in saved) == ("# Keywords comment" in text)
        assert "# Server comment\nserver_url:" in saved

        cfg = load_config(path, apply_env_overrides=False)
        assert [variant.id for variant in cfg.filters.watched_variants] == ["E483045-000"]
        cfg.filters.watched_variants = []  # Unwatch
        save_config(cfg, path)
        assert load_config(path, apply_env_overrides=False).filters.watched_variants == []

    def test_empty_legacy_key_keeps_the_comments_below_its_end_of_line_comment(
        self, tmp_path: Path,
    ):
        path = tmp_path / "config.yaml"
        path.write_text(
            "filters:\n  gender:\n  - men\n  watched_urls: []  # deprecated\n"
            "\n# -- Server --\n# Enables the action buttons.\nserver_url: ''\n",
            encoding="utf-8",
        )
        save_config(load_config(path, apply_env_overrides=False), path)

        saved = path.read_text(encoding="utf-8")
        assert "watched_urls" not in saved
        assert "# -- Server --\n# Enables the action buttons.\nserver_url:" in saved

    def test_env_watched_urls_are_not_duplicated_on_restart(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ):
        """``FILTER_WATCHED_URLS`` is applied (and saved) on every start."""
        monkeypatch.setenv("FILTER_WATCHED_URLS", _WATCH_URL)
        path = tmp_path / "config.yaml"
        for _restart in range(3):
            save_config(load_config(path), path)
        assert [variant.id for variant in load_config(path).filters.watched_variants] == [
            "E483045-000",
        ]

    @pytest.mark.parametrize(
        "emptied", ["watched_variants", "ignored_keywords", "ignored_products"],
    )
    def test_emptying_a_list_keeps_the_comments_below_it(self, tmp_path: Path, emptied: str):
        """E.g. unwatching the last variant must not delete the next section's comments."""
        path = tmp_path / "config.yaml"
        path.write_text(textwrap.dedent("""\
            filters:
              watched_variants:
              - id: E100000-000
                color: '09'
                size: '003'

              # Keywords comment
              ignored_keywords:
              - oxford
              # Ignored comment
              ignored_products:
              - id: E200000-000

            # Server comment
            server_url: ""
        """), encoding="utf-8")

        cfg = load_config(path, apply_env_overrides=False)
        setattr(cfg.filters, emptied, [])
        save_config(cfg, path)

        text = path.read_text(encoding="utf-8")
        assert f"{emptied}: []" in text
        assert "# Keywords comment\n  ignored_keywords:" in text
        assert "# Ignored comment\n  ignored_products:" in text
        assert "# Server comment\nserver_url:" in text

    @pytest.mark.parametrize("key_line", [
        pytest.param("  {key}:  # my list\n", id="eol_comment"),
        pytest.param("  {key}:\n  # my list\n", id="comment_under_key"),
    ])
    @pytest.mark.parametrize("key,item,refill", [
        pytest.param(
            "watched_variants", "  - id: E100000-000\n    color: '09'\n    size: '003'\n",
            [WatchedVariant(id="E200000-000", color="01", size="004")],
            id="mappings",
        ),
        pytest.param("ignored_keywords", "  - oxford\n", ["socks"], id="scalars"),
    ])
    def test_emptying_a_list_with_comments_on_its_key_line_writes_valid_yaml(
        self, tmp_path: Path, key_line: str, key: str, item: str, refill: list[Any],
    ):
        """Unwatching the last variant must never leave an unreadable config.yaml behind."""
        path = tmp_path / "config.yaml"
        path.write_text(
            "filters:\n" + key_line.format(key=key) + item
            + "\n# Server comment\nserver_url: 'http://localhost'\nport: 8000\n",
            encoding="utf-8",
        )
        cfg = load_config(path, apply_env_overrides=False)
        setattr(cfg.filters, key, [])
        save_config(cfg, path)

        emptied = load_config(path, apply_env_overrides=False)
        assert getattr(emptied.filters, key) == []
        assert (emptied.server_url, emptied.port) == ("http://localhost", 8000)
        text = path.read_text(encoding="utf-8")
        assert "# my list" in text
        assert "# Server comment\nserver_url:" in text

        setattr(emptied.filters, key, refill)
        save_config(emptied, path)
        assert getattr(load_config(path, apply_env_overrides=False).filters, key) == refill

    @pytest.mark.parametrize("rendered", [
        pytest.param("filters: [\n", id="invalid_yaml"),
        pytest.param("uniqlo:\n  country: fr/fr\n", id="different_config"),
    ])
    def test_save_refuses_a_render_that_would_not_read_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rendered: str,
    ):
        """A merge bug must fail the save, never corrupt or silently change the file."""
        path = tmp_path / "config.yaml"
        save_config(AppConfig(), path)
        before = path.read_text(encoding="utf-8")
        monkeypatch.setattr(
            "uniqlo_sales_alerter.config._render_yaml", lambda data, config_file: rendered,
        )

        with pytest.raises(ConfigWriteError):
            save_config(AppConfig(), path)
        assert path.read_text(encoding="utf-8") == before
        assert issubclass(ConfigWriteError, OSError), "callers handle it like a failed write"

    def test_keys_added_on_save_stay_above_the_next_sections_comments(self, tmp_path: Path):
        """A minimal config gains the missing keys without misplacing any comment."""
        path = tmp_path / "config.yaml"
        path.write_text(textwrap.dedent("""\
            uniqlo:
              country: de/de  # Germany

            # Notification settings
            notifications:
              notify_on: new_deals
        """), encoding="utf-8")

        save_config(load_config(path, apply_env_overrides=False), path)

        text = path.read_text(encoding="utf-8")
        assert "country: de/de  # Germany\n" in text
        assert "  sale_paths: []\n\n# Notification settings\nnotifications:\n" in text

    def test_shipped_config_keeps_every_comment(self, tmp_path: Path):
        """Saving the example config changes nothing; emptying its lists keeps every comment."""
        path = tmp_path / "config.yaml"
        original = _SHIPPED_CONFIG.read_text(encoding="utf-8")
        path.write_text(original, encoding="utf-8")

        save_config(load_config(path, apply_env_overrides=False), path)
        assert path.read_text(encoding="utf-8") == original

        cfg = load_config(path, apply_env_overrides=False)
        for name in ("watched_variants", "ignored_products", "ignored_keywords", "gender"):
            setattr(cfg.filters, name, [])
        cfg.filters.sizes = SizeFilters()
        cfg.notifications.alert_reasons = []
        save_config(cfg, path)
        assert _comment_lines(path.read_text(encoding="utf-8")) == _comment_lines(original)
        assert load_config(path, apply_env_overrides=False).filters.watched_variants == []

    def test_env_placeholders_survive_a_save(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ):
        """``${VAR}`` secrets stay placeholders on disk instead of being written in plain text."""
        monkeypatch.setenv("TEST_BOT_TOKEN", "secret-token")
        monkeypatch.setenv("TEST_SMTP_PORT", "465")
        path = tmp_path / "config.yaml"
        path.write_text(textwrap.dedent("""\
            notifications:
              channels:
                telegram:
                  bot_token: "${TEST_BOT_TOKEN}"
                email:
                  smtp_port: ${TEST_SMTP_PORT}
        """), encoding="utf-8")

        cfg = load_config(path, apply_env_overrides=False)
        assert cfg.notifications.channels.telegram.bot_token == "secret-token"
        cfg.filters.min_sale_percentage = 20
        save_config(cfg, path)

        text = path.read_text(encoding="utf-8")
        assert "${TEST_BOT_TOKEN}" in text and "secret-token" not in text
        assert "${TEST_SMTP_PORT}" in text
        assert "min_sale_percentage: 20" in text

    def test_changed_value_replaces_placeholder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setenv("TEST_BOT_TOKEN", "old-token")
        path = tmp_path / "config.yaml"
        path.write_text(
            'notifications:\n  channels:\n    telegram:\n      bot_token: "${TEST_BOT_TOKEN}"\n',
            encoding="utf-8",
        )
        cfg = load_config(path, apply_env_overrides=False)
        cfg.notifications.channels.telegram.bot_token = "new-token"
        save_config(cfg, path)
        assert "new-token" in path.read_text(encoding="utf-8")


class TestConfigFileLocation:
    def test_defaults_follow_config_file_env(self, isolated_paths):
        """``$CONFIG_FILE`` (set per test by conftest) is the default load/save target."""
        assert config_path() == isolated_paths.config_file
        save_config(AppConfig.model_validate({"uniqlo": {"country": "fr/fr"}}))
        assert isolated_paths.config_file.exists()
        assert load_config(apply_env_overrides=False).uniqlo.country == "fr/fr"

    def test_non_mapping_yaml_is_rejected(self, tmp_path: Path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text("- just\n- a list\n")
        with pytest.raises(ValueError, match="YAML mapping"):
            load_config(config_file)
