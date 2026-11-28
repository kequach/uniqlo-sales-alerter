"""Settings web UI — renders the configuration page from its packaged template.

The page itself (HTML, CSS and JavaScript) lives in ``static/settings.html``;
this module only fills in its placeholders.
"""

from __future__ import annotations

import html
import json
from functools import cache
from importlib.resources import files
from typing import Any

from uniqlo_sales_alerter import __version__
from uniqlo_sales_alerter.config import SUPPORTED_COUNTRIES, capabilities_for
from uniqlo_sales_alerter.notifications.base import FAVICON_LINK, PROJECT_URL

_TEMPLATE_PATH = ("static", "settings.html")
_FULL_SUPPORT_GROUP = "Full Support"
_LIMITED_SUPPORT_GROUP = "Limited Support (no discount %)"

#: ``<``, ``>`` and ``&`` are escaped so config values can never close the
#: ``<script type="application/json">`` element they are embedded in.
_JSON_SCRIPT_ESCAPES = str.maketrans({"<": "\\u003c", ">": "\\u003e", "&": "\\u0026"})


@cache
def _template() -> str:
    return files("uniqlo_sales_alerter").joinpath(*_TEMPLATE_PATH).read_text(encoding="utf-8")


def _country_options(selected: str) -> str:
    """``<option>`` groups for every supported storefront.

    A country that isn't in :data:`SUPPORTED_COUNTRIES` (set by hand in
    ``config.yaml``) is listed too, so saving the form never silently
    replaces it with the first option.
    """
    groups: dict[str, list[str]] = {_FULL_SUPPORT_GROUP: [], _LIMITED_SUPPORT_GROUP: []}
    for path, name in SUPPORTED_COUNTRIES.items():
        group = (
            _LIMITED_SUPPORT_GROUP
            if capabilities_for(path.split("/")[0]).is_limited
            else _FULL_SUPPORT_GROUP
        )
        groups[group].append(f'<option value="{path}">{html.escape(name)} ({path})</option>')

    lines: list[str] = []
    if selected and selected not in SUPPORTED_COUNTRIES:
        custom = html.escape(selected)
        lines.append(f'          <option value="{custom}">Custom ({custom})</option>')
    for label, options in groups.items():
        lines.append(f'          <optgroup label="{label}">')
        lines.extend(f"            {option}" for option in options)
        lines.append("          </optgroup>")
    return "\n".join(lines)


def build_settings_page(config_data: dict[str, Any]) -> str:
    """Return the settings page with *config_data* (already redacted) pre-populated."""
    replacements = {
        "__FAVICON_LINK__": FAVICON_LINK,
        "__VERSION__": __version__,
        "__PROJECT_URL__": PROJECT_URL,
        "__COUNTRY_OPTIONS__": _country_options(config_data.get("uniqlo", {}).get("country", "")),
        # Last, so text inside the config can never be mistaken for a placeholder.
        "__CONFIG_JSON__": json.dumps(config_data, indent=2).translate(_JSON_SCRIPT_ESCAPES),
    }
    page = _template()
    for placeholder, value in replacements.items():
        page = page.replace(placeholder, value)
    return page
