"""Tests for the settings page: the renderer and the page's own script."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from uniqlo_sales_alerter.api.routes import redact_secrets
from uniqlo_sales_alerter.config import AppConfig
from uniqlo_sales_alerter.settings_ui import build_settings_page

_CONFIG_SCRIPT_RE = re.compile(
    r'<script type="application/json" id="config-data">(.*?)</script>', re.DOTALL,
)
_NODE = shutil.which("node")
_HARNESS = Path(__file__).with_name("settings_page_harness.js")


def _embedded_config(page: str) -> dict[str, Any]:
    match = _CONFIG_SCRIPT_RE.search(page)
    assert match, "config JSON script element missing"
    return json.loads(match.group(1))


def _run_page_script(tmp_path: Path, config: dict[str, Any], steps: str) -> Any:
    """Load the settings page for *config* in Node, run the JS *steps*, return their result."""
    page = tmp_path / "settings.html"
    rendered = build_settings_page(redact_secrets(AppConfig.model_validate(config).model_dump()))
    page.write_text(rendered, encoding="utf-8")
    steps_file = tmp_path / "steps.js"
    steps_file.write_text(steps, encoding="utf-8")
    assert _NODE is not None
    completed = subprocess.run(
        [_NODE, str(_HARNESS), str(page), str(steps_file)],
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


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


@pytest.mark.skipif(_NODE is None, reason="Node.js is needed to run the page script")
class TestSettingsPageScript:
    """The page's JavaScript, run against a minimal DOM (``settings_page_harness.js``)."""

    @pytest.mark.parametrize("kind,configured,added", [
        ("pants", "32inch", "34inch"),
        ("shoes", "42", "43"),
    ])
    def test_size_chips_can_be_added_and_removed(
        self, tmp_path: Path, kind: str, configured: str, added: str,
    ):
        result = _run_page_script(tmp_path, {"filters": {"sizes": {kind: [configured]}}}, f"""
            ctx.element("sizes-{kind}-select").value = "{added}";
            ctx.fire("sizes-{kind}-select", "change");
            const shown = ctx.element("sizes-{kind}-chips").innerHTML;
            ctx.clickChip("sizes-{kind}-chips", "data-idx", 0);
            ctx.fire("config-form", "submit");
            await ctx.flush();
            return {{shown, saved: ctx.requests.at(-1).body.filters.sizes.{kind}}};
        """)
        assert configured in result["shown"] and added in result["shown"]
        assert result["saved"] == [added]

    def test_list_auto_save_leaves_other_unsaved_edits_alone(self, tmp_path: Path):
        """Removing a keyword saves only the lists; an unsaved form edit stays unsaved."""
        config = {"filters": {"min_sale_percentage": 50, "ignored_keywords": ["socks", "tights"]}}
        result = _run_page_script(tmp_path, config, """
            ctx.element("min-sale").value = "10";
            ctx.clickChip("ignored-keywords-chips", "data-kw-idx", 0);
            await ctx.flush();
            const sent = ctx.requests.at(-1).body.filters;
            return {keywords: sent.ignored_keywords, min_sale: sent.min_sale_percentage,
                    form: ctx.element("min-sale").value};
        """)
        assert result == {"keywords": ["tights"], "min_sale": 50, "form": "10"}

    def test_list_entries_are_escaped(self, tmp_path: Path):
        config = {"filters": {
            "watched_variants": [{
                "id": "E100000-000",
                "name": "<img src=x onerror=alert(1)>",
                "url": "javascript:alert(1)",
            }],
            "ignored_keywords": ["<b>bold</b>"],
        }}
        result = _run_page_script(tmp_path, config, """
            return {watched: ctx.element("watched-list").innerHTML,
                    keywords: ctx.element("ignored-keywords-chips").innerHTML};
        """)
        assert "<img" not in result["watched"] and "&lt;img src=x" in result["watched"]
        assert "javascript:" not in result["watched"]
        assert "<b>" not in result["keywords"] and "&lt;b&gt;bold" in result["keywords"]
