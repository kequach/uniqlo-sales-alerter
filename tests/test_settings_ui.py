"""Tests for the settings page renderer."""

from __future__ import annotations

import json
import re
from typing import Any

from uniqlo_sales_alerter.settings_ui import build_settings_page

_CONFIG_SCRIPT_RE = re.compile(
    r'<script type="application/json" id="config-data">(.*?)</script>', re.DOTALL,
)


def _embedded_config(page: str) -> dict[str, Any]:
    match = _CONFIG_SCRIPT_RE.search(page)
    assert match, "config JSON script element missing"
    return json.loads(match.group(1))


class TestBuildSettingsPage:
    def test_config_round_trips_through_the_embedded_json(self):
        data = {
            "uniqlo": {"country": "de/de"},
            "filters": {"ignored_keywords": ["a<b>&c", "</script><script>alert(1)</script>"]},
        }
        page = build_settings_page(data)
        assert _embedded_config(page) == data
        assert "<script>alert(1)" not in page

    def test_all_placeholders_are_filled(self):
        page = build_settings_page({"uniqlo": {"country": "de/de"}})
        assert not re.search(r"__[A-Z_]+__", page)

    def test_placeholder_text_inside_the_config_is_left_alone(self):
        data = {"uniqlo": {"country": "de/de"}, "filters": {"ignored_keywords": ["__VERSION__"]}}
        assert _embedded_config(build_settings_page(data)) == data

    def test_unlisted_country_stays_selectable(self):
        """Saving the form must not silently swap a hand-configured country."""
        page = build_settings_page({"uniqlo": {"country": "de/en"}})
        assert '<option value="de/en">Custom (de/en)</option>' in page

    def test_supported_country_is_not_duplicated(self):
        page = build_settings_page({"uniqlo": {"country": "de/de"}})
        assert page.count('value="de/de"') == 1
        assert "Custom (" not in page
