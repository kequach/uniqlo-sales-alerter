# Project Conventions

Core conventions for the Uniqlo Sales Alerter. These apply to every request in this repository.

## After every change

- Run `python -m pytest tests/ --tb=short` and fix any failures before finishing — **only when code in `src/` or `tests/` was modified**. Skip for documentation-only changes (`README.md`, `CHANGELOG.md`, `.github/instructions/`, `.cursor/rules/`, etc.).
- Run `python -m ruff check src/ tests/` and fix any lint errors — **same rule: only when code was modified**.
- Update `CHANGELOG.md` under the **current version** section for user-visible changes. The current version is the `version` field in `pyproject.toml` — never invent a new version number. Whenever the changelog is updated, also update the current version header's date to today's date (format: `## vX.Y.Z — YYYY-MM-DD`).
- When fixing a bug that was introduced **within the current unreleased version**, do not add a new `Fixed` entry — instead edit the existing changelog entry for that feature so it describes the correct final behaviour. Only document a `Fixed` entry when the bug affected a **previously released** version. (If unsure whether a behaviour shipped in an earlier release, check `git log`/`git tag`.)
- Update `README.md` when user-facing behaviour changes: new config options, new CLI flags, new API endpoints, changed notification format, new Docker examples, or anything a user would need to know.
- When modifying `config.yaml`, add or preserve comments that explain any new or changed keys and list supported option values where applicable.

## Before finishing

If any user-visible changes were made to source files in `src/` during this session (new features, bug fixes, config options, UI changes, API endpoints), verify that `CHANGELOG.md` was also updated. If not, add the missing entry now. Internal-only changes (test refactoring, code cleanup with no behaviour change, documentation-only) do not need a changelog entry.

## Architecture

- **Country capabilities**: Use `config.capabilities` (the `CountryCapabilities` registry in `config.py`) for any country-specific logic. Never hardcode country checks like `if country == "ph"`.
- **Price display** has three states in all notification channels:
  - `has_known_discount=True` and `discount_percentage > 0` — strikethrough with percentage
  - `has_known_discount=False` — "Sale" label (limited countries, unknown discount)
  - `has_known_discount=True` and `discount_percentage == 0` — just the price, no label
- **`has_known_discount`** is determined by whether the item came from the sale feed (`in_sale_feed`), not by the `promo` field.
- **Stock verification**: Every country uses the v5 stock API (`StockVerifier`). Sizes without stock are dropped, and items without any in-stock size are dropped. When an item's stock can't be fetched it is kept with its listing data, and its last known stock level is preserved so no fake `RESTOCKED` tag appears; variants missing because a listing page failed keep theirs too. Each size links to a watched colour, else the colour the previous check linked while it is in stock and not low, else the colour with the most units.
- **Product URLs**: Always `/{priceGroup}?colorDisplayCode=XX&sizeDisplayCode=YYY`, built with `build_product_url`. Legacy `colorCode`/`sizeCode` URLs (pre-1.7 PH/TH configs) are still parsed by `parse_variant_codes` / `parse_uniqlo_url`.
- **Runtime**: Config changes go through `Runtime.update_config()` (atomic under the config lock) or `Runtime.reload()`; never mutate the active config in place. Checks run one at a time via `Runtime.run_check()`. State that must outlive a reload (catch-up flag, in-memory state fallback) lives in `CheckerMemory`, shared from each sale checker to its replacement.
- **Settings page**: Lives in `src/uniqlo_sales_alerter/static/settings.html` (package data). Escape every dynamic value with `esc()` / `safeUrl()` before inserting it as HTML.

## Validation for API and filtering changes

When any code in `src/` is modified that touches **data retrieval** (`clients/uniqlo.py`, `fetch_sale_products`, `_fetch_all`, `_fetch_page`), **stock verification** (`StockVerifier`, `pick_in_stock_variant`), **filtering** (`apply_filters`, `matching_sizes`, `CountryCapabilities`, `listing_sources`, `SUPPORTED_COUNTRIES`), or **URL construction** (`build_product_url`, `build_variant_urls`), you **must** also run the e2e country sweep before finishing:

```
python -m pytest tests/test_e2e_html_preview.py -m e2e -v --tb=short
```

Fix any failures. These tests verify that every supported storefront's listing API still returns products, that the pipeline works for each capability combination, and that generated product URLs use the correct format and point at resolvable products.

## Config and settings

- `server_url` is host-only (no port). The `port` field is separate. Use `config.full_server_url` to get the combined URL.
- The web UI auto-saves watched variants and ignored products immediately; other settings require "Save & Reload".

## Notifications

- All four channels (email, Telegram, console, HTML report) must stay consistent: same information, same price display logic, same action buttons.
- Email expands deals into per-variant rows (one listing per colour+size). Other channels show all sizes in one listing.
- Watched items show "Unwatch" instead of "Watch" in action buttons.
- When `server_url` is configured, include a Settings link in the footer.
