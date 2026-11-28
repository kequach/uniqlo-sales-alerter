---
description: Testing conventions
applyTo: "tests/**/*.py"
---

# Testing Conventions

## Fixtures and helpers

- Use `sample_deal(**overrides)` from `conftest.py` to build `SaleItem` objects. Never construct `SaleItem(...)` manually in tests.
- Use `_make_email_cfg(**overrides)` for `EmailChannelConfig` in notification tests.
- Use `noop_verify()` and `noop_watched_fetch()` from conftest to isolate filter/check tests from stock verification.
- Tests never touch the real config or state: the autouse `isolated_paths` fixture points `CONFIG_FILE` and `STATE_FILE` at a per-test temp dir (use it to read what was saved).
- Settings-page JavaScript is tested by running the real page in Node against a minimal DOM stub: `_run_page_script(tmp_path, config, steps)` in `test_settings_ui.py` (harness: `settings_page_harness.js`). These tests skip when Node.js isn't installed.

## Country configs in client tests

- Tests for `fetch_sale_products` must use a country whose `CountryCapabilities.listing_sources` include the endpoints being tested:
  - v5 discount only: `de/de`
  - v5 discount + limitedOffer: `id/en` (also `ph/en`, `th/en`, `us/en`, …)
  - sale_paths: `sg/en` (with `sale_paths` configured)

## E2E country representatives

- The e2e sweep runs the full pipeline for one representative per distinct `listing_sources` combination; countries within the same group share identical pipeline code paths.
  - `de/de` — v5_disc only (covers uk, fr, es, it, be, nl, dk, se, au, in, kr)
  - `id/en` — v5_disc + v5_ltd (covers vn, my, ph, th, us, ca, jp)
  - `sg/en` — v5_disc + sale_paths
- `TestEveryCountryListing` additionally probes every storefront in `SUPPORTED_COUNTRIES`: one single-item request per listing source (catches per-country API migrations) and a stock lookup for a few listed products, which must report a purchasable variant (otherwise stock verification would silently drop every deal of that country).
- When adding a new country, add it to both `_COUNTRY_CAPABILITIES` and `SUPPORTED_COUNTRIES` in `config.py`. Only if it introduces a new `listing_sources` combination, add a representative to `_REPRESENTATIVE_STYLES` in `test_e2e_html_preview.py`.

## Parametrize over copy-paste

- When 3+ tests follow the same pattern with different inputs, use `@pytest.mark.parametrize`.
- Example: SMTP error tests are parametrized, not duplicated.
