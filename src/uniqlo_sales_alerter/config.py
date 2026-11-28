"""Configuration loading, validation, and persistence.

Reads ``config.yaml`` (or the file named by ``$CONFIG_FILE``), resolves
``${ENV_VAR}`` placeholders from the environment, and exposes the result as
typed Pydantic models.

When no YAML file is present the entire configuration can be supplied via
environment variables (see :data:`_ENV_MAP`).  Env vars are also applied as
overrides on top of a YAML file when both are present.
"""

from __future__ import annotations

import copy
import io
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.tokens import CommentToken

from uniqlo_sales_alerter.models.products import DEFAULT_PRICE_GROUP, parse_variant_codes

logger = logging.getLogger(__name__)

CONFIG_FILE_ENV = "CONFIG_FILE"
_DEFAULT_CONFIG_NAME = "config.yaml"
_TIME_FORMAT = "%H:%M"
_ENV_VAR_RE = re.compile(r"\$\{([^}]+)\}")
_TRUTHY = frozenset({"1", "true", "yes"})


def config_path() -> Path:
    """Location of the config file: ``$CONFIG_FILE`` or ``./config.yaml``."""
    return Path(os.environ.get(CONFIG_FILE_ENV) or Path.cwd() / _DEFAULT_CONFIG_NAME)


# ---------------------------------------------------------------------------
# ${VAR} placeholders
# ---------------------------------------------------------------------------


def _substitute_env_vars(text: str, *, warn: bool = True) -> str:
    """Replace every ``${VAR}`` in *text* with ``os.environ[VAR]`` (empty when unset)."""

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        value = os.environ.get(name, "")
        if not value and warn:
            logger.warning("Environment variable %s is not set", name)
        return value

    return _ENV_VAR_RE.sub(_replace, text)


def _resolve_env_vars(value: object, *, warn: bool = True) -> object:
    """Recursively resolve ``${VAR}`` placeholders in a loaded YAML structure."""
    if isinstance(value, str):
        return _substitute_env_vars(value, warn=warn)
    if isinstance(value, dict):
        return {key: _resolve_env_vars(val, warn=warn) for key, val in value.items()}
    if isinstance(value, list):
        return [_resolve_env_vars(item, warn=warn) for item in value]
    return value


# ---------------------------------------------------------------------------
# Environment variable → config mapping
# ---------------------------------------------------------------------------

_EnvKind = Literal["str", "int", "float", "bool", "list"]

_ENV_MAP: tuple[tuple[str, tuple[str, ...], _EnvKind], ...] = (
    # (ENV_VAR_NAME, config path, value kind)
    # -- uniqlo --
    ("UNIQLO_COUNTRY",                   ("uniqlo", "country"),                        "str"),
    ("UNIQLO_CHECK_INTERVAL",            ("uniqlo", "check_interval_minutes"),         "int"),
    ("SCHEDULED_CHECKS",                 ("uniqlo", "scheduled_checks"),               "list"),
    ("UNIQLO_SALE_PATHS",                ("uniqlo", "sale_paths"),                     "list"),
    # -- filters --
    ("FILTER_GENDER",                    ("filters", "gender"),                        "list"),
    ("FILTER_MIN_SALE_PERCENTAGE",       ("filters", "min_sale_percentage"),           "float"),
    ("FILTER_SIZES_CLOTHING",            ("filters", "sizes", "clothing"),             "list"),
    ("FILTER_SIZES_PANTS",               ("filters", "sizes", "pants"),                "list"),
    ("FILTER_SIZES_SHOES",               ("filters", "sizes", "shoes"),                "list"),
    ("FILTER_SIZES_ONE_SIZE",            ("filters", "sizes", "one_size"),             "bool"),
    ("FILTER_WATCHED_URLS",              ("filters", "watched_urls"),                  "list"),
    ("FILTER_IGNORED_IDS",               ("filters", "ignored_products"),              "list"),
    ("FILTER_IGNORED_KEYWORDS",          ("filters", "ignored_keywords"),              "list"),
    # -- server --
    ("SERVER_URL",                       ("server_url",),                              "str"),
    ("PORT",                             ("port",),                                    "int"),
    # -- notifications --
    ("NOTIFY_ON",                        ("notifications", "notify_on"),               "str"),
    ("CHECK_ON_STARTUP",                 ("notifications", "check_on_startup"),        "bool"),
    ("PREVIEW_CLI",                      ("notifications", "preview_cli"),             "bool"),
    ("PREVIEW_HTML",                     ("notifications", "preview_html"),            "bool"),
    ("NOTIFY_LOW_STOCK_THRESHOLD",       ("notifications", "low_stock_threshold"),     "int"),
    ("NOTIFY_SUPPRESS_LOW_STOCK_ALERTS", ("notifications", "suppress_low_stock_alerts"), "bool"),
    ("NOTIFY_STATE_RETENTION_DAYS",      ("notifications", "state_retention_days"),    "int"),
    ("NOTIFY_ALERT_REASONS",             ("notifications", "alert_reasons"),           "list"),
    # -- telegram --
    ("TELEGRAM_ENABLED",    ("notifications", "channels", "telegram", "enabled"),      "bool"),
    ("TELEGRAM_BOT_TOKEN",  ("notifications", "channels", "telegram", "bot_token"),    "str"),
    ("TELEGRAM_CHAT_ID",    ("notifications", "channels", "telegram", "chat_id"),      "str"),
    # -- quiet hours --
    ("QUIET_HOURS_ENABLED",              ("quiet_hours", "enabled"),                   "bool"),
    ("QUIET_HOURS_START",                ("quiet_hours", "start"),                     "str"),
    ("QUIET_HOURS_END",                  ("quiet_hours", "end"),                       "str"),
    # -- email / SMTP --
    ("EMAIL_ENABLED",       ("notifications", "channels", "email", "enabled"),         "bool"),
    ("SMTP_HOST",           ("notifications", "channels", "email", "smtp_host"),       "str"),
    ("SMTP_PORT",           ("notifications", "channels", "email", "smtp_port"),       "int"),
    ("SMTP_USE_TLS",        ("notifications", "channels", "email", "use_tls"),         "bool"),
    ("SMTP_USER",           ("notifications", "channels", "email", "smtp_user"),       "str"),
    ("SMTP_PASSWORD",       ("notifications", "channels", "email", "smtp_password"),   "str"),
    ("SMTP_FROM",           ("notifications", "channels", "email", "from_address"),    "str"),
    ("SMTP_TO",             ("notifications", "channels", "email", "to_addresses"),    "list"),
)


def _coerce(value: str, kind: _EnvKind) -> Any:
    """Convert a raw env var string to the Python type named by *kind*."""
    if kind == "int":
        return int(value)
    if kind == "float":
        return float(value)
    if kind == "bool":
        return value.strip().lower() in _TRUTHY
    if kind == "list":
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


def _set_nested(data: dict[str, Any], keys: tuple[str, ...], value: Any) -> None:
    """Set a value in a nested dict, creating intermediate dicts as needed."""
    for key in keys[:-1]:
        data = data.setdefault(key, {})
    data[keys[-1]] = value


def _config_from_env() -> dict[str, Any]:
    """Build a (partial) config dict from environment variables.

    Only env vars that are actually set are included; missing ones are
    left to Pydantic defaults.
    """
    result: dict[str, Any] = {}
    for env_name, path, kind in _ENV_MAP:
        raw = os.environ.get(env_name)
        if raw is not None:
            _set_nested(result, path, _coerce(raw, kind))
    return result


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge *override* into *base* (override wins)."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(merged.get(key), dict) and isinstance(value, dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


# ---------------------------------------------------------------------------
# Shared value helpers
# ---------------------------------------------------------------------------


def _coerce_time(value: Any, what: str) -> str:
    """Normalise *value* to zero-padded ``HH:MM`` or raise ``ValueError``.

    Integers are accepted too: PyYAML (YAML 1.1) reads an unquoted ``8:00``
    as the sexagesimal number 480.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        hours, minutes = divmod(value, 60)
        value = f"{hours}:{minutes:02d}"
    text = str(value).strip()
    try:
        return datetime.strptime(text, _TIME_FORMAT).strftime(_TIME_FORMAT)
    except ValueError:
        raise ValueError(
            f"Invalid {what} {text!r} — expected 24-hour HH:MM (e.g. '12:00')",
        ) from None


def _parse_time(value: str) -> time:
    return datetime.strptime(value, _TIME_FORMAT).time()


def parse_uniqlo_url(url: str) -> dict[str, str]:
    """Extract ``id``, ``price_group``, ``color`` and ``size`` from a product URL.

    Accepts ``…/products/{id}/{priceGroup}?colorDisplayCode=…&sizeDisplayCode=…``
    as well as the legacy ``…/products/{id}?colorCode=COL09&sizeCode=SMA003``
    form (see :func:`parse_variant_codes`).  Missing parts come back empty,
    except the price group, which defaults to ``"00"``.
    """
    segments = [segment for segment in urlparse(url).path.split("/") if segment]
    product_id = price_group = ""
    if "products" in segments:
        after = segments[segments.index("products") + 1:]
        product_id = after[0] if after else ""
        price_group = after[1] if len(after) > 1 else ""
    color, size = parse_variant_codes(url)
    return {
        "id": product_id,
        "price_group": price_group or DEFAULT_PRICE_GROUP,
        "color": color,
        "size": size,
    }


# ---------------------------------------------------------------------------
# Pydantic config models
# ---------------------------------------------------------------------------


class UniqloConfig(BaseModel):
    """Uniqlo storefront and check scheduling settings."""

    country: str = "de/de"
    check_interval_minutes: int = Field(default=30, ge=0)
    scheduled_checks: list[str] = Field(default_factory=list)
    sale_paths: list[str] = Field(default_factory=list)

    @field_validator("scheduled_checks", mode="before")
    @classmethod
    def _normalise_scheduled_checks(cls, value: Any) -> Any:
        """Normalise check times to ``HH:MM``, dropping blanks and duplicates."""
        if not isinstance(value, list):
            return value
        times = (
            _coerce_time(entry, "scheduled check time")
            for entry in value
            if str(entry).strip()
        )
        return list(dict.fromkeys(times))


class SizeFilters(BaseModel):
    """Size names a deal must offer (empty lists disable that category's filter)."""

    clothing: list[str] = Field(default_factory=list)
    pants: list[str] = Field(default_factory=list)
    shoes: list[str] = Field(default_factory=list)
    one_size: bool = False


class WatchedVariant(BaseModel):
    """A specific product colour+size combination to always track."""

    url: str = ""
    id: str = ""
    price_group: str = DEFAULT_PRICE_GROUP
    name: str = ""
    color: str = ""
    color_name: str = ""
    size: str = ""
    size_name: str = ""

    @model_validator(mode="after")
    def _fill_from_url(self) -> WatchedVariant:
        """Parse ``id``, ``color``, ``size``, ``price_group`` from the URL."""
        if self.url and not self.id:
            fields = parse_uniqlo_url(self.url)
            self.id = fields["id"]
            self.price_group = fields["price_group"]
            self.color = self.color or fields["color"]
            self.size = self.size or fields["size"]
        return self

    @property
    def key(self) -> tuple[str, str, str]:
        """``(PRODUCT_ID, color, size)``: entries with equal keys watch the same variant."""
        return self.id.upper(), self.color, self.size


class IgnoredProduct(BaseModel):
    """A product to suppress from all results (any colour/size)."""

    id: str = ""
    url: str = ""
    name: str = ""

    @model_validator(mode="after")
    def _fill_from_url(self) -> IgnoredProduct:
        """Extract the product ID from the URL when ``id`` is blank."""
        if self.url and not self.id:
            self.id = parse_uniqlo_url(self.url)["id"]
        return self


class FilterConfig(BaseModel):
    """Which deals to surface: gender, discount, sizes, watched and ignored items."""

    gender: list[str] = Field(default_factory=lambda: ["men", "women"])
    min_sale_percentage: float = Field(default=50.0, ge=0, le=100)
    sizes: SizeFilters = Field(default_factory=SizeFilters)
    watched_variants: list[WatchedVariant] = Field(default_factory=list)
    ignored_products: list[IgnoredProduct] = Field(default_factory=list)
    ignored_keywords: list[str] = Field(default_factory=list)
    watched_urls: list[str] = Field(default_factory=list, exclude=True)

    @field_validator("ignored_products", mode="before")
    @classmethod
    def _coerce_ignored(cls, value: Any) -> Any:
        """Allow env-var shorthand: plain ID strings become objects."""
        if isinstance(value, list):
            return [{"id": entry} if isinstance(entry, str) else entry for entry in value]
        return value

    @field_validator("ignored_keywords", mode="before")
    @classmethod
    def _coerce_keywords(cls, value: Any) -> Any:
        """Allow env-var shorthand: a single comma-separated string becomes a list."""
        if isinstance(value, str):
            return [keyword.strip() for keyword in value.split(",") if keyword.strip()]
        return value

    @model_validator(mode="after")
    def _migrate_watched_urls(self) -> FilterConfig:
        """Move legacy ``watched_urls`` into ``watched_variants``.

        Variants that are already watched are skipped: ``FILTER_WATCHED_URLS``
        delivers the same URLs again on every start.
        """
        known = {wv.key for wv in self.watched_variants}
        for url in self.watched_urls:
            variant = WatchedVariant(url=url)
            if variant.id and variant.key not in known:
                self.watched_variants.append(variant)
                known.add(variant.key)
        self.watched_urls = []
        return self


class TelegramChannelConfig(BaseModel):
    """Telegram Bot API credentials."""

    enabled: bool = False
    bot_token: str = ""
    chat_id: str = ""


class EmailChannelConfig(BaseModel):
    """SMTP settings for email notifications."""

    enabled: bool = False
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    use_tls: bool = True
    smtp_user: str = ""
    smtp_password: str = ""
    from_address: str = ""
    to_addresses: list[str] = Field(default_factory=list)


class ChannelsConfig(BaseModel):
    """All notification channel settings."""

    telegram: TelegramChannelConfig = Field(default_factory=TelegramChannelConfig)
    email: EmailChannelConfig = Field(default_factory=EmailChannelConfig)


AlertReason = Literal["new", "new_variant", "restocked", "price_drop", "price_rise"]
_DEFAULT_ALERT_REASONS: tuple[AlertReason, ...] = ("new", "new_variant", "price_drop")


class NotificationConfig(BaseModel):
    """Notification behaviour and channel configuration."""

    preview_cli: bool = False
    preview_html: bool = False
    notify_on: Literal["all_then_new", "new_deals", "every_check"] = "all_then_new"
    check_on_startup: bool = True
    low_stock_threshold: int = Field(default=3, ge=0)
    suppress_low_stock_alerts: bool = False
    state_retention_days: int = Field(default=30, ge=0)
    alert_reasons: list[AlertReason] = Field(
        default_factory=lambda: list(_DEFAULT_ALERT_REASONS),
    )
    channels: ChannelsConfig = Field(default_factory=ChannelsConfig)

    @field_validator("alert_reasons", mode="before")
    @classmethod
    def _normalise_alert_reasons(cls, value: Any) -> Any:
        """Accept comma-separated/env-style values and normalise labels."""
        if isinstance(value, str):
            items: list[Any] = value.split(",")
        elif isinstance(value, list):
            items = value
        else:
            return value
        return [
            str(item).strip().lower().replace("-", "_").replace(" ", "_")
            for item in items
            if str(item).strip()
        ]

    @field_validator("alert_reasons")
    @classmethod
    def _dedupe_alert_reasons(cls, value: list[AlertReason]) -> list[AlertReason]:
        """Drop repeated reasons, keeping the first occurrence."""
        return list(dict.fromkeys(value))


class QuietHoursConfig(BaseModel):
    """A daily window during which periodic checks are skipped."""

    enabled: bool = False
    start: str = "01:00"
    end: str = "08:00"

    @field_validator("start", "end", mode="before")
    @classmethod
    def _normalise_time(cls, value: Any, info: ValidationInfo) -> str:
        return _coerce_time(value, f"quiet_hours.{info.field_name}")

    def is_active(self, moment: time) -> bool:
        """True when *moment* falls inside the enabled window (which may wrap midnight)."""
        if not self.enabled:
            return False
        start, end = _parse_time(self.start), _parse_time(self.end)
        if start <= end:
            return start <= moment < end
        return moment >= start or moment < end


# ---------------------------------------------------------------------------
# Country capabilities registry
# ---------------------------------------------------------------------------

ListingSource = Literal["v5_disc", "v5_ltd", "sale_paths"]


@dataclass(frozen=True)
class CountryCapabilities:
    """Describes how the Uniqlo API behaves for one country.

    ``listing_sources`` — the sale-listing queries that return data:
    ``"v5_disc"`` (``flagCodes=discount``), ``"v5_ltd"``
    (``flagCodes=limitedOffer``), and ``"sale_paths"`` (one query per
    configured ``uniqlo.sale_paths`` category ID).

    ``is_limited`` — ``True`` when the API hides original prices, so
    discount percentages are unknown and deals show a generic "Sale"
    label instead.
    """

    listing_sources: tuple[ListingSource, ...] = ("v5_disc",)
    is_limited: bool = False


_DISCOUNT_ONLY = CountryCapabilities()
_DISCOUNT_AND_LIMITED = CountryCapabilities(listing_sources=("v5_disc", "v5_ltd"))
_LIMITED_PRICING = CountryCapabilities(
    listing_sources=("v5_disc", "v5_ltd"), is_limited=True,
)

_COUNTRY_CAPABILITIES: dict[str, CountryCapabilities] = {
    # Europe, Oceania, India — full pricing, discount flag only
    "de": _DISCOUNT_ONLY,
    "uk": _DISCOUNT_ONLY,
    "fr": _DISCOUNT_ONLY,
    "es": _DISCOUNT_ONLY,
    "it": _DISCOUNT_ONLY,
    "be": _DISCOUNT_ONLY,
    "nl": _DISCOUNT_ONLY,
    "dk": _DISCOUNT_ONLY,
    "se": _DISCOUNT_ONLY,
    "au": _DISCOUNT_ONLY,
    "in": _DISCOUNT_ONLY,
    # South-east Asia — full pricing, discount + limited-offer flags
    "id": _DISCOUNT_AND_LIMITED,
    "vn": _DISCOUNT_AND_LIMITED,
    "my": _DISCOUNT_AND_LIMITED,
    "ph": _DISCOUNT_AND_LIMITED,
    "th": _DISCOUNT_AND_LIMITED,
    # Limited support — original prices hidden, discount % unknown
    "us": _LIMITED_PRICING,
    "ca": _LIMITED_PRICING,
    "jp": _LIMITED_PRICING,
    "kr": CountryCapabilities(is_limited=True),
    "sg": CountryCapabilities(listing_sources=("v5_disc", "sale_paths"), is_limited=True),
}

_DEFAULT_CAPABILITIES = CountryCapabilities()

#: Storefront paths (``country/language``) offered in the settings UI, in
#: display order.  Every path's country code must exist in the registry above.
SUPPORTED_COUNTRIES: dict[str, str] = {
    "de/de": "Germany",
    "uk/en": "United Kingdom",
    "fr/fr": "France",
    "es/es": "Spain",
    "it/it": "Italy",
    "be/fr": "Belgium — FR",
    "be/nl": "Belgium — NL",
    "nl/nl": "Netherlands",
    "dk/en": "Denmark",
    "se/en": "Sweden",
    "au/en": "Australia",
    "in/en": "India",
    "id/en": "Indonesia",
    "vn/vi": "Vietnam",
    "ph/en": "Philippines",
    "my/en": "Malaysia",
    "th/en": "Thailand",
    "us/en": "United States",
    "ca/en": "Canada",
    "jp/ja": "Japan",
    "kr/ko": "South Korea",
    "sg/en": "Singapore",
}

#: The API client ID uses ISO codes where the storefront path does not.
_CLIENT_ID_COUNTRY_OVERRIDES: dict[str, str] = {"uk": "gb"}


def capabilities_for(country_code: str) -> CountryCapabilities:
    """Return the API capabilities for *country_code* (e.g. ``"de"``)."""
    return _COUNTRY_CAPABILITIES.get(country_code, _DEFAULT_CAPABILITIES)


class AppConfig(BaseModel):
    """The complete application configuration."""

    uniqlo: UniqloConfig = Field(default_factory=UniqloConfig)
    filters: FilterConfig = Field(default_factory=FilterConfig)
    notifications: NotificationConfig = Field(default_factory=NotificationConfig)
    quiet_hours: QuietHoursConfig = Field(default_factory=QuietHoursConfig)
    server_url: str = ""
    port: int = 8000

    @model_validator(mode="after")
    def _normalise_gender(self) -> AppConfig:
        self.filters.gender = [gender.upper() for gender in self.filters.gender]
        return self

    @property
    def country_code(self) -> str:
        """First segment of the country path, e.g. ``'de'`` from ``'de/de'``."""
        return self.uniqlo.country.split("/")[0]

    @property
    def lang_code(self) -> str:
        """Second segment of the country path, e.g. ``'de'`` from ``'de/de'``."""
        parts = self.uniqlo.country.split("/")
        return parts[1] if len(parts) > 1 else parts[0]

    @property
    def base_url(self) -> str:
        """Commerce API products endpoint for the configured storefront."""
        return (
            f"https://www.uniqlo.com/{self.country_code}"
            f"/api/commerce/v5/{self.lang_code}/products"
        )

    @property
    def client_id(self) -> str:
        """Value of the ``x-fr-clientid`` header the API expects."""
        country = _CLIENT_ID_COUNTRY_OVERRIDES.get(self.country_code, self.country_code)
        return f"uq.{country}.web-spa"

    @property
    def product_page_base(self) -> str:
        """Storefront product page prefix, e.g. ``https://www.uniqlo.com/de/de/products``."""
        return f"https://www.uniqlo.com/{self.uniqlo.country}/products"

    @property
    def capabilities(self) -> CountryCapabilities:
        """API capabilities for the configured country."""
        return capabilities_for(self.country_code)

    @property
    def full_server_url(self) -> str:
        """``server_url`` with the configured port appended."""
        if not self.server_url:
            return ""
        return f"{self.server_url.rstrip('/')}:{self.port}"


# ---------------------------------------------------------------------------
# YAML persistence
# ---------------------------------------------------------------------------
#
# ruamel.yaml keeps the comment lines that *follow* a value inside the
# innermost entry of its last line: slot 0 of a sequence item's comment entry
# or slot 2 of a mapping key's entry, together with that line's end-of-line
# comment.  Before a collection is replaced or removed, or keys are appended
# after it, those lines are detached and re-attached to whatever now ends
# that spot of the document; end-of-line comments stay where they are.

_SEQ_ITEM_TAIL = 0
_MAP_VALUE_TAIL = 2
_KEY_LINES_BELOW = 3

#: Keys that older versions used.  Their values are migrated when the config
#: is loaded, so the keys are dropped from the file on save; otherwise the old
#: value would be migrated again on every load, undoing later edits.
_LEGACY_KEYS: tuple[tuple[str, ...], ...] = (("filters", "watched_urls"),)


class ConfigWriteError(OSError):
    """The configuration was not saved because the rendered YAML wouldn't read back.

    An :class:`OSError` so that callers treat it like any other failed write.
    """


def _tail_slot(container: CommentedMap | CommentedSeq) -> int:
    return _SEQ_ITEM_TAIL if isinstance(container, CommentedSeq) else _MAP_VALUE_TAIL


def _take_tail_comment(container: CommentedMap | CommentedSeq, key: Any) -> CommentToken | None:
    """Detach the comment lines below ``container[key]``, keeping its end-of-line comment."""
    value = container[key]
    if isinstance(value, CommentedMap | CommentedSeq) and value:
        last = next(reversed(value)) if isinstance(value, CommentedMap) else len(value) - 1
        return _take_tail_comment(value, last)
    entry = container.ca.items.get(key)
    slot = _tail_slot(container)
    if not entry or len(entry) <= slot or entry[slot] is None:
        return None
    token = entry[slot]
    if token.value.startswith("\n"):
        entry[slot] = None
        return token
    end_of_line, _, below = token.value.partition("\n")
    if not below:
        return None
    tail = copy.copy(token)
    tail.value = "\n" + below
    token.value = end_of_line + "\n"
    return tail


def _put_tail_comment(
    container: CommentedMap | CommentedSeq, key: Any, token: CommentToken,
) -> None:
    """Attach *token* below ``container[key]`` (the inverse of :func:`_take_tail_comment`)."""
    value = container[key]
    if isinstance(value, dict) and value:
        if not isinstance(value, CommentedMap):
            value = container[key] = CommentedMap(value)
        _put_tail_comment(value, next(reversed(value)), token)
        return
    if isinstance(value, list) and value:
        if not isinstance(value, CommentedSeq):
            value = container[key] = CommentedSeq(value)
        _put_tail_comment(value, len(value) - 1, token)
        return
    entry = container.ca.items.setdefault(key, [None, None, None, None])
    slot = _tail_slot(container)
    while len(entry) <= slot:
        entry.append(None)
    if entry[slot] is None:
        entry[slot] = token
    else:
        # The token's leading newline ends the line it followed; the existing
        # comment already ends with one.
        entry[slot].value += token.value.removeprefix("\n")


def _replace_list(target: CommentedMap, key: Any, values: list[Any]) -> None:
    """Set ``target[key]`` to *values*, keeping the comments around the old list.

    The comment above the first item and end-of-line comments (by position)
    carry over; the lines below the list move below the new one, or below
    ``key: []`` when it is now empty.
    """
    new_seq = CommentedSeq(values)
    tail = None
    if key in target:
        old = target[key]
        tail = _take_tail_comment(target, key)
        if not new_seq:
            _move_key_lines_below_eol(target, key)
        elif isinstance(old, CommentedSeq):
            if old.ca.comment:
                new_seq.ca.comment = old.ca.comment
            for index, entry in old.ca.items.items():
                if index < len(new_seq):
                    new_seq.ca.items[index] = entry
    target[key] = new_seq
    if tail is not None:
        _put_tail_comment(target, key, tail)


def _move_key_lines_below_eol(target: CommentedMap, key: Any) -> None:
    """Make the comments of ``target[key]``'s key line valid for a ``[]`` value.

    Above a block list, the comment lines between the key and its first item
    sit in their own slot of the key's entry; with a flow value such as
    ``[]`` that slot makes ruamel.yaml emit invalid YAML, so the lines move
    below the key line's end-of-line comment.
    """
    entry = target.ca.items.get(key)
    if not entry or len(entry) <= _KEY_LINES_BELOW or entry[_KEY_LINES_BELOW] is None:
        return
    lines, entry[_KEY_LINES_BELOW] = entry[_KEY_LINES_BELOW], None
    if not lines:
        return
    text = "".join(" " * line.column + line.value for line in lines)
    if entry[_MAP_VALUE_TAIL] is None:
        token = copy.copy(lines[0])
        token.value = "\n" + text
        entry[_MAP_VALUE_TAIL] = token
    else:
        entry[_MAP_VALUE_TAIL].value += text


def _legacy_entries(document: CommentedMap) -> list[tuple[CommentedMap, str]]:
    """``(mapping, key)`` for every :data:`_LEGACY_KEYS` entry present in *document*."""
    found = []
    for *parents, key in _LEGACY_KEYS:
        node: Any = document
        for parent in parents:
            node = node.get(parent) if isinstance(node, dict) else None
        if isinstance(node, CommentedMap) and key in node:
            found.append((node, key))
    return found


def _drop_legacy_keys(document: CommentedMap, yaml_writer: YAML) -> CommentedMap:
    """Return *document* without its :data:`_LEGACY_KEYS`, keeping the comments below them.

    A legacy key's own comments go with it.  The lines below its value are
    attached to an empty ``key: []`` and the document is re-parsed, which
    hands them to the following key; only then is the legacy key deleted.
    A first key with nothing after it to carry those lines stays, empty.
    """
    legacy = _legacy_entries(document)
    if not legacy:
        return document
    for mapping, key in legacy:
        tail = _take_tail_comment(mapping, key)
        mapping.ca.items.pop(key, None)
        mapping[key] = CommentedSeq()
        if tail is not None:
            mapping.ca.items[key] = [None, None, tail, None]
    buffer = io.StringIO()
    yaml_writer.dump(document, buffer)
    document = yaml_writer.load(buffer.getvalue())
    for mapping, key in _legacy_entries(document):
        keys = list(mapping)
        index = keys.index(key)
        tail = _take_tail_comment(mapping, key)
        if tail is not None:
            if index == 0:
                _put_tail_comment(mapping, key, tail)
                continue
            _put_tail_comment(mapping, keys[index - 1], tail)
        del mapping[key]
        mapping.ca.items.pop(key, None)
    return document


def _placeholder_matches(current: object, value: object) -> bool:
    """True when *current* is a ``${VAR}`` template that still resolves to *value*."""
    if not isinstance(current, str) or not _ENV_VAR_RE.search(current):
        return False
    resolved = _substitute_env_vars(current, warn=False)
    if isinstance(value, str):
        return resolved == value
    try:
        return yaml.safe_load(resolved) == value
    except yaml.YAMLError:
        return False


def _deep_update_yaml(target: CommentedMap, source: dict[str, Any]) -> None:
    """Recursively merge *source* into the loaded YAML *target*, preserving comments.

    Lists are replaced wholesale, keeping the comments around them (see
    :func:`_replace_list`).  Scalars written as ``${VAR}`` placeholders are
    kept whenever the placeholder still resolves to the value being saved,
    so env-supplied secrets are never written back in plain text.  Keys
    missing from the file are appended to their mapping, below its last
    entry but above the comment lines that follow the mapping.
    """
    last_key = next(reversed(target), None)
    for key, value in source.items():
        current = target.get(key)
        if isinstance(value, dict) and isinstance(current, CommentedMap):
            _deep_update_yaml(current, value)
        elif isinstance(value, list):
            _replace_list(target, key, value)
        elif not _placeholder_matches(current, value):
            target[key] = value
    _keep_tail_below_appended_keys(target, last_key)


def _keep_tail_below_appended_keys(target: CommentedMap, previous_last_key: Any) -> None:
    """Keep the comment lines below a mapping there when keys were appended to it."""
    if previous_last_key is None or not target:
        return
    last_key = next(reversed(target))
    if last_key != previous_last_key and (tail := _take_tail_comment(target, previous_last_key)):
        _put_tail_comment(target, last_key, tail)


def _render_yaml(data: dict[str, Any], path: Path) -> str:
    """Render *data* merged into the existing YAML at *path*, keeping its comments."""
    yaml_writer = YAML()
    yaml_writer.preserve_quotes = True

    to_write: Any = data
    if path.exists():
        existing = yaml_writer.load(path.read_text(encoding="utf-8"))
        if isinstance(existing, CommentedMap):
            existing = _drop_legacy_keys(existing, yaml_writer)
            _deep_update_yaml(existing, data)
            to_write = existing

    buffer = io.StringIO()
    yaml_writer.dump(to_write, buffer)
    return buffer.getvalue()


def _read_yaml_config(text: str, source: Path, *, warn: bool = True) -> dict[str, Any]:
    """Parse config YAML *text* and resolve its ``${VAR}`` placeholders."""
    raw = yaml.safe_load(text) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{source} must contain a YAML mapping at the top level")
    return {key: _resolve_env_vars(val, warn=warn) for key, val in raw.items()}


def save_config(config: AppConfig, path: Path | str | None = None) -> None:
    """Persist *config* to YAML (:func:`config_path` by default).

    The existing file is updated in place so its comments, key order and
    ``${VAR}`` placeholders survive.  The result is rendered in memory and
    only written once it reads back as *config*, so a broken or different
    ``config.yaml`` is never left behind.  (It is not written via a temp
    file plus rename: that fails on single-file Docker bind mounts.)

    Raises :class:`OSError` when the file can't be written — including
    :class:`ConfigWriteError` when the rendered YAML doesn't read back.
    """
    config_file = Path(path) if path else config_path()
    data = config.model_dump()
    rendered = _render_yaml(data, config_file)
    try:
        reads_back = AppConfig.model_validate(
            _read_yaml_config(rendered, config_file, warn=False),
        ).model_dump() == data
    except (yaml.YAMLError, ValueError) as exc:
        raise ConfigWriteError(f"{config_file} was not saved: invalid YAML ({exc})") from exc
    if not reads_back:
        raise ConfigWriteError(f"{config_file} was not saved: it would not read back unchanged")
    config_file.write_text(rendered, encoding="utf-8")
    logger.debug("Configuration written to %s", config_file)


def load_config(
    path: Path | str | None = None,
    *,
    apply_env_overrides: bool = True,
) -> AppConfig:
    """Load and validate the configuration (:func:`config_path` by default).

    Resolution order (later wins):

    1. Pydantic defaults
    2. The YAML file (with ``${VAR}`` placeholder substitution)
    3. Environment variables (``UNIQLO_COUNTRY``, ``FILTER_GENDER``, …)
       — only when *apply_env_overrides* is ``True`` (the default).

    Set *apply_env_overrides* to ``False`` when reloading after a web-UI
    save so that the persisted YAML is the sole source of truth.
    """
    config_file = Path(path) if path else config_path()

    resolved: dict[str, Any] = {}
    if config_file.exists():
        resolved = _read_yaml_config(config_file.read_text(encoding="utf-8"), config_file)
    else:
        logger.info("No config file at %s — building config from env vars", config_file)

    if apply_env_overrides:
        resolved = _deep_merge(resolved, _config_from_env())

    return AppConfig.model_validate(resolved)
