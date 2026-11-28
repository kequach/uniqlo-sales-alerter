# Uniqlo Sales Alerter

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/docker-hub-2496ED.svg)](https://hub.docker.com/r/kequach/uniqlo-sales-alerter)

A self-hosted server that monitors [Uniqlo](https://www.uniqlo.com) sales and sends you notifications when items match your criteria. It talks directly to Uniqlo's internal Commerce API.

![Mail report](docs/img/mail.png)

## Table of Contents

- [Quick Start](#quick-start)
- [Configuration](#configuration)
- [Notifications](#notifications)
- [Deployment](#deployment)
- [Preview Modes](#preview-modes)
- [REST API](#rest-api)
- [Development](#development)

## Quick Start

Start with Docker, no config needed. Set everything up in the browser:

```bash
docker run -d --name uniqlo-alerter -p 8000:8000 kequach/uniqlo-sales-alerter
```

Open **http://localhost:8000/settings** to configure your country, filters, sizes, and notification channels. Click **Save & Reload** to apply. The app ships with reasonable defaults (Germany, 50% min discount, no notifications enabled).

![Web UI settings page](docs/img/webUI.png)

The settings page covers everything: country, scheduling, quiet hours, filters, watched variants, ignored products, and notification channels. Changes are saved to `config.yaml` and applied immediately without a restart. For long-term use, mount a config file so settings survive container recreation.

### Docker with config file

Copy the [example config](config.yaml) and adjust to your needs:

```yaml
uniqlo:
  country: "de/de"                       # see supported countries below
  check_interval_minutes: 30

filters:
  gender: [men, women]
  min_sale_percentage: 30
  sizes:
    clothing: [S, M, L]

notifications:
  channels:
    email:
      enabled: true
      smtp_user: "you@gmail.com"
      smtp_password: "your-app-password"
      from_address: "you@gmail.com"
      to_addresses: ["you@gmail.com"]
```

See [`config.yaml`](config.yaml) for all available options.

Start with Docker Compose (using the shipped [`docker-compose.yml`](docker-compose.yml)):

```bash
docker compose up -d
```

Or with `docker run`:

```bash
docker run -d \
  --name uniqlo-alerter \
  -p 8000:8000 \
  -v ./config.yaml:/app/config.yaml \
  -v alerter-state:/app/data \
  -e STATE_FILE=/app/data/.seen_variants.json \
  --restart unless-stopped \
  kequach/uniqlo-sales-alerter
```

> You can edit the config at any time via the web UI at `http://localhost:8000/settings`.

<details>
<summary><strong>Docker with env vars only</strong></summary>

Skip the config file and pass everything as `-e` flags. Env vars are applied on every startup and written to `config.yaml`. Only values differing from defaults need to be set:

```bash
docker run -d \
  --name uniqlo-alerter \
  -p 8000:8000 \
  -v alerter-state:/app/data \
  -e STATE_FILE=/app/data/.seen_variants.json \
  -e UNIQLO_COUNTRY=de/de \
  -e UNIQLO_CHECK_INTERVAL=30 \
  -e FILTER_GENDER=men,women \
  -e FILTER_MIN_SALE_PERCENTAGE=30 \
  -e FILTER_SIZES_CLOTHING=S,M,L \
  -e EMAIL_ENABLED=true \
  -e SMTP_USER=you@gmail.com \
  -e SMTP_PASSWORD=your-app-password \
  -e SMTP_FROM=you@gmail.com \
  -e SMTP_TO=you@gmail.com \
  --restart unless-stopped \
  kequach/uniqlo-sales-alerter
```

See the full [env var reference](#environment-variables).

</details>

<details>
<summary><strong>Without Docker</strong></summary>

Requires [Python 3.11+](https://www.python.org/downloads/). On Linux/macOS you may need `python3` instead of `python`.

```bash
git clone https://github.com/kequach/uniqlo-sales-alerter.git
cd uniqlo-sales-alerter
python3 -m venv .venv
source .venv/bin/activate        # Linux/macOS
# .venv\Scripts\activate         # Windows
pip install -e .
python -m uniqlo_sales_alerter              # start the server
python -m uniqlo_sales_alerter --preview-html  # or preview deals in browser
```

> **Debian / Raspberry Pi OS (Bookworm+):** If `python3 -m venv` fails, install the venv module first: `sudo apt install python3-full`

Or [download the ZIP](https://github.com/kequach/uniqlo-sales-alerter/archive/refs/heads/main.zip), extract it, and run the same venv + install steps in the extracted folder. The server runs on `http://localhost:8000`. The web UI lives at `/settings`, API docs at `/docs`.

</details>

## Configuration

You can configure things through the web UI, `config.yaml`, or [environment variables](#environment-variables). On startup, env vars get merged into `config.yaml` so all settings end up in one place. The [example config](config.yaml) has comments explaining every option.

The config file is `./config.yaml` by default; point elsewhere with `--config PATH` or the `CONFIG_FILE` env var. Values in the file can reference environment variables as `${VAR}`. Such placeholders stay in the file when settings are saved, as long as they still resolve to the saved value, so secrets like `bot_token: "${TELEGRAM_BOT_TOKEN}"` are never written to disk in plain text.

<details>
<summary><strong>Supported countries</strong></summary>

**Full support** (discount percentage, original vs. sale price, all filters):

| Country | Value | | Country | Value |
|---------|-------|-|---------|-------|
| Germany | `de/de` | | Australia | `au/en` |
| UK | `uk/en` | | India | `in/en` |
| France | `fr/fr` | | Indonesia | `id/en` |
| Spain | `es/es` | | Vietnam | `vn/vi` |
| Italy | `it/it` | | Philippines | `ph/en` |
| Belgium (FR) | `be/fr` | | Malaysia | `my/en` |
| Belgium (NL) | `be/nl` | | Thailand | `th/en` |
| Netherlands | `nl/nl` | | | |
| Denmark | `dk/en` | | | |
| Sweden | `se/en` | | | |

**Limited support** (sale-flagged items only, no discount percentage):

| Country | Value |
|---------|-------|
| United States | `us/en` |
| Canada | `ca/en` |
| Japan | `jp/ja` |
| South Korea | `kr/ko` |
| Singapore | `sg/en` |

Limited countries show a "Sale" label instead of a discount percentage. The `min_sale_percentage` filter is automatically skipped; gender and size filters still work.

**Singapore** requires `sale_paths`, see [sale category paths](#sale-category-paths).

</details>

### Filters

Filter by gender (`men`, `women`, `unisex`, `kids`, `baby`), minimum discount percentage, and sizes. Only in-stock sizes are shown. See [`config.yaml`](config.yaml) for all options.

<details>
<summary><strong>Size filter reference</strong></summary>

| Category | Config key | Valid values |
|----------|-----------|-------------|
| Clothing | `clothing` | `XXS`, `XS`, `S`, `M`, `L`, `XL`, `XXL`, `3XL` |
| Pants | `pants` | `22inch` – `40inch` |
| Shoes | `shoes` | `37` – `43` (half sizes supported) |
| One Size | `one_size` | Boolean (bags, hats, accessories) |

A product matches if it has at least one in-stock size that matches any of your configured values.

</details>

### Watched variants and ignored products

![Watched variants and ignored products in the settings UI](docs/img/variants.png)

**Watched variants** let you monitor specific items (colour + size) even when they're not on sale. Paste a Uniqlo product URL in the web UI or add it to `config.yaml`. You'll be notified when a watched variant first shows up in stock, gets a new size, or its discount grows; enable the `restocked` / `price_rise` [alert categories](#change-tags-and-alert-categories) to also hear about restocks and price rises. Watched items appear with a **WATCHED** badge and bypass all filters.

```yaml
filters:
  watched_variants:
    - url: "https://www.uniqlo.com/de/de/products/E483045-000/00?colorDisplayCode=70&sizeDisplayCode=003"
```

**Ignored products** are hidden from all results. Add by product ID or URL. Watched variants take precedence, so a watched variant still shows up even if its product is ignored.

```yaml
filters:
  ignored_products:
    - id: "E483049-000"
```

Product names and metadata are pulled from the API on startup and whenever the settings are saved.

**Ignored keywords** let you filter out products by name. Any product whose name contains one of the specified words (case-insensitive substring match) is hidden from all results. Managed in the web UI with chip-style controls or directly in the config. Active ignored keywords are shown in every notification footer.

```yaml
filters:
  ignored_keywords:
    - "oxford hemd"
    - "oversized"
```

### Scheduling

```yaml
uniqlo:
  check_interval_minutes: 60            # periodic, respects quiet hours (0 to disable)
  scheduled_checks: ["12:00", "18:00"]  # fixed daily times, ignores quiet hours

quiet_hours:
  enabled: true
  start: "01:00"                        # 24h format, may cross midnight
  end: "08:00"
```

Both modes can be used together. If a scheduled check ran recently, the next periodic check is skipped.

### Server URL

Set `server_url` to get **Ignore**, **Watch/Unwatch** action buttons and a **Settings** link in your notifications. The `port` is appended automatically. Leave it empty to hide the buttons.

```yaml
server_url: "http://192.168.1.50"
port: 8000
```

<details>
<summary><strong>Sale category paths (Singapore)</strong></summary>

Singapore organises sale items into category paths. Without `sale_paths` configured, the alerter will miss most items. You can find path IDs in the sale page URL (`...?path=5856`):

```yaml
uniqlo:
  country: "sg/en"
  sale_paths: ["5855", "5856", "5857", "5858"]
```

Known paths: `5855` (all), `5856` (men), `5857` (women), `5858` (kids).

</details>

<details>
<summary><strong>Environment variables</strong></summary>

Every config option can be set via env vars. They are applied on every startup, override the values in `config.yaml`, and are written back to it. Changes made in the web UI take effect right away, but an env var wins again at the next restart, so remove the variable once you manage that setting in the UI.

| Env variable | Type | Config equivalent |
|---|---|---|
| `CONFIG_FILE` | path | Location of `config.yaml` (default `./config.yaml`; same as `--config`) |
| `STATE_FILE` | path | Location of the seen-variant state (default `./.seen_variants.json`) |
| `UNIQLO_COUNTRY` | string | `uniqlo.country` |
| `UNIQLO_CHECK_INTERVAL` | int | `uniqlo.check_interval_minutes` |
| `SCHEDULED_CHECKS` | comma-separated | `uniqlo.scheduled_checks` |
| `UNIQLO_SALE_PATHS` | comma-separated | `uniqlo.sale_paths` |
| `QUIET_HOURS_ENABLED` | true/false | `quiet_hours.enabled` |
| `QUIET_HOURS_START` | string (HH:MM) | `quiet_hours.start` |
| `QUIET_HOURS_END` | string (HH:MM) | `quiet_hours.end` |
| `FILTER_GENDER` | comma-separated | `filters.gender` |
| `FILTER_MIN_SALE_PERCENTAGE` | float | `filters.min_sale_percentage` |
| `FILTER_SIZES_CLOTHING` | comma-separated | `filters.sizes.clothing` |
| `FILTER_SIZES_PANTS` | comma-separated | `filters.sizes.pants` |
| `FILTER_SIZES_SHOES` | comma-separated | `filters.sizes.shoes` |
| `FILTER_SIZES_ONE_SIZE` | true/false | `filters.sizes.one_size` |
| `FILTER_WATCHED_URLS` | comma-separated | `filters.watched_urls` (auto-migrated to `watched_variants`) |
| `FILTER_IGNORED_IDS` | comma-separated | `filters.ignored_products` (IDs only, names blank) |
| `FILTER_IGNORED_KEYWORDS` | comma-separated | `filters.ignored_keywords` |
| `SERVER_URL` | string | `server_url` |
| `PORT` | int | `port` |
| `NOTIFY_ON` | string | `notifications.notify_on` |
| `CHECK_ON_STARTUP` | true/false | `notifications.check_on_startup` |
| `PREVIEW_CLI` | true/false | `notifications.preview_cli` |
| `PREVIEW_HTML` | true/false | `notifications.preview_html` |
| `NOTIFY_LOW_STOCK_THRESHOLD` | int | `notifications.low_stock_threshold` |
| `NOTIFY_SUPPRESS_LOW_STOCK_ALERTS` | true/false | `notifications.suppress_low_stock_alerts` |
| `NOTIFY_STATE_RETENTION_DAYS` | int | `notifications.state_retention_days` |
| `NOTIFY_ALERT_REASONS` | comma-separated | `notifications.alert_reasons` |
| `TELEGRAM_ENABLED` | true/false | `notifications.channels.telegram.enabled` |
| `TELEGRAM_BOT_TOKEN` | string | `notifications.channels.telegram.bot_token` |
| `TELEGRAM_CHAT_ID` | string | `notifications.channels.telegram.chat_id` |
| `EMAIL_ENABLED` | true/false | `notifications.channels.email.enabled` |
| `SMTP_HOST` | string | `notifications.channels.email.smtp_host` |
| `SMTP_PORT` | int | `notifications.channels.email.smtp_port` |
| `SMTP_USE_TLS` | true/false | `notifications.channels.email.use_tls` |
| `SMTP_USER` | string | `notifications.channels.email.smtp_user` |
| `SMTP_PASSWORD` | string | `notifications.channels.email.smtp_password` |
| `SMTP_FROM` | string | `notifications.channels.email.from_address` |
| `SMTP_TO` | comma-separated | `notifications.channels.email.to_addresses` |

</details>

## Notifications

### Email

Sends HTML emails with product images, prices, discount badges, and direct links for each colour+size variant.

**Gmail setup:** enable [2-Step Verification](https://myaccount.google.com), create an [App Password](https://myaccount.google.com/apppasswords), then configure:

```yaml
notifications:
  channels:
    email:
      enabled: true
      smtp_host: "smtp.gmail.com"
      smtp_port: 587
      use_tls: true
      smtp_user: "you@gmail.com"
      smtp_password: "your-app-password"
      from_address: "you@gmail.com"
      to_addresses: ["you@gmail.com"]
```

<details>
<summary><strong>Other email providers</strong></summary>

| Provider | `smtp_host` | `smtp_port` | Notes |
|----------|-------------|-------------|-------|
| Gmail | `smtp.gmail.com` | `587` | Requires [App Password](https://support.google.com/accounts/answer/185833). |
| Outlook / Microsoft 365 | `smtp.office365.com` | `587` | Use full email as `smtp_user`. |
| Yahoo | `smtp.mail.yahoo.com` | `587` | Requires [App Password](https://help.yahoo.com/kb/generate-manage-third-party-passwords-sln15241.html). |
| Custom / self-hosted | Your server | `587` or `465` | `use_tls: true` for STARTTLS (587) or implicit TLS (465). |

</details>

### Telegram

Sends photo messages with the product image, colour, price, discount, sizes, and a link to the product page.

1. Message [@BotFather](https://t.me/BotFather), send `/newbot`, copy the **bot token**.
2. Send a message to your bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` for your **chat ID**.
3. Configure:

```yaml
notifications:
  channels:
    telegram:
      enabled: true
      bot_token: "123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"
      chat_id: "987654321"
```

### How notifications are triggered

#### Modes

| Mode | Config value | Behaviour |
|------|-------------|-----------|
| **All then new** *(default)* | `all_then_new` | The first check after a (re)start sends every matching deal; after that only deals with a change (see below). Saving settings doesn't repeat the full batch. |
| **New deals only** | `new_deals` | Only deals with a change, also right after a restart. |
| **Every check** | `every_check` | Sends all matching deals every time. Good for daily digests. |

#### Change tags and alert categories

Every check compares the matching deals with the state saved by earlier checks (see [State](#state)) and tags each colour+size variant with the reason it is reported:

| Tag | Alert category | When |
|---|---|---|
| `NEW` | `new` | The product has never been seen before |
| `NEW VARIANT` | `new_variant` | A known product gains a new colour/size |
| `PRICE DROP X% → Y%` | `price_drop` | The discount is higher than any seen before for that variant |
| `PRICE RISE X% → Y%` | `price_rise` | The discount is lower than any seen before for that variant |
| `RESTOCKED` | `restocked` | A sold-out or vanished variant is back, or a low-stock variant climbed back to normal stock |

Outside the catch-up batch, a deal is sent when at least one of its variants carries a tag from a category listed in `notifications.alert_reasons` (default: `new`, `new_variant`, `price_drop`). Tags from other categories still show on deals that are sent anyway. In `every_check` mode every matching deal is sent, tagged.

Each variant is remembered as `product_id:color:size:discount%`, plus its last stock level (`in` / `low` / `oos`) and when it was last seen. Unknown-discount countries (US, CA, JP, KR, SG) use the literal `sale` instead of the percentage.

Each size of a deal links to one colour: the colour you watch, if any; otherwise the colour the previous check linked, as long as it is in stock and not running low; otherwise the colour with the most units. A size therefore doesn't switch colours, and get tagged `NEW VARIANT`, just because another colour has a few more units.

#### Trigger matrix

| Event | Notification with the default `alert_reasons`? |
|---|---|
| Product seen for the first time | Yes — `NEW` |
| New size or colour on a known product | Yes — `NEW VARIANT` |
| Discount increases | Yes — `PRICE DROP` |
| Discount decreases | Only if `price_rise` is enabled |
| A size, or the whole product, sells out or leaves the results | Silent |
| A sold-out or vanished variant comes back | Only if `restocked` is enabled |
| A listing page or a stock lookup fails | Silent; the affected variants keep their last known stock, so they don't come back as `RESTOCKED` |
| A low-stock variant climbs above the threshold | Only if `restocked` is enabled |
| Stock changes but stays above the threshold, or drops to low stock | Never |
| A variant is at or below the threshold while `suppress_low_stock_alerts` is on | Deferred until it climbs above the threshold |

With `notifications.suppress_low_stock_alerts: true`, variants at or below the low-stock threshold are kept out of the saved state and carry no tags, so they only alert once their quantity climbs above the threshold. That is useful when you don't want to be pinged every time an item restocks with only 2 units. Low-stock sizes still appear inside notifications that are sent for other reasons.

#### State

All modes share the state file `.seen_variants.json` (location configurable via `STATE_FILE`), which survives restarts; delete it to start over. Variants that sold out or stopped matching are forgotten after `notifications.state_retention_days` (default `30`, `0` = never), so if they reappear later they count as `NEW` again. Variants that are still in the results are never forgotten.

If the state file can't be written, the alerter logs an error and keeps the state in memory until the next restart. If it can't be read, or is corrupt, the state from the previous check is used instead. Right after a start there is no previous check: a corrupt file is then replaced with a fresh one, and an unreadable file makes the check fail with an error rather than re-sending every deal as new.

#### Notification Triggers settings

The web UI's **Notification Triggers** section (between Schedule and General) exposes:

- **Alert Categories** — checkboxes for `new`, `new_variant`, `restocked`, `price_drop`, and `price_rise`. By default, new items, new variants, and price drops trigger alerts; restocks and price rises are opt-in.
- **Suppress Low-Stock Alerts** — toggles the `suppress_low_stock_alerts` flag described above (off by default). Turn it on to stop being pinged about items that restock with only a handful of units; the alert fires once the quantity climbs above the threshold.
- **Low-Stock Threshold** — integer, default `3`. A variant is considered low stock when its remaining quantity is at or below this number. When positive this setting is **authoritative** — it overrides the Uniqlo API's own `LOW_STOCK` flag, so a variant the API calls "low" at 50 units won't be badged (or suppressed) if you only care about ≤3. Set to `0` to disable the numeric comparison and fall back to the API's flag as the sole signal.
- **State Retention (days)** — how long sold-out or no-longer-matching variants are remembered (see [State](#state)).

## Deployment

<details>
<summary><strong>Updating</strong></summary>

**Docker Compose:**

```bash
docker compose pull && docker compose up -d
```

**Docker run:**

```bash
docker stop uniqlo-alerter && docker rm uniqlo-alerter
docker pull kequach/uniqlo-sales-alerter
docker run -d \
  --name uniqlo-alerter \
  -p 8000:8000 \
  -v ./config.yaml:/app/config.yaml \
  -v alerter-state:/app/data \
  -e STATE_FILE=/app/data/.seen_variants.json \
  --restart unless-stopped \
  kequach/uniqlo-sales-alerter
```

**Git install:**

```bash
./update.sh
```

Or manually:

```bash
source .venv/bin/activate
git pull && pip install -e .
sudo systemctl restart uniqlo-alerter   # if using systemd
```

</details>

<details>
<summary><strong>Docker tips</strong></summary>

```bash
docker compose logs -f              # live logs
docker compose down                 # stop and remove
```

**Quick preview** (starts the server with terminal output enabled; stop it with Ctrl+C once the first check has printed its deals):

```bash
docker run --rm -p 8000:8000 \
  -v ./config.yaml:/app/config.yaml:ro \
  kequach/uniqlo-sales-alerter \
  python -m uniqlo_sales_alerter --preview-cli
```

With a read-only (`:ro`) config the alerter just logs that it can't write `config.yaml` and runs with the loaded settings; changes in the web UI can't be saved in that mode.

The state file (`.seen_variants.json`) is stored in the `alerter-state` named volume so it survives restarts. The image is available on [Docker Hub](https://hub.docker.com/r/kequach/uniqlo-sales-alerter) for `linux/amd64` and `linux/arm64`. The container healthcheck probes `/health` on `$PORT` (default `8000`); if you change the port, set it via the `PORT` env var.

</details>

<details>
<summary><strong>Linux (systemd)</strong></summary>

**1. Install:**

```bash
cd /opt
sudo git clone https://github.com/kequach/uniqlo-sales-alerter.git
sudo chown -R $(whoami):$(whoami) uniqlo-sales-alerter
cd uniqlo-sales-alerter

python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

**2. Create the service:**

```bash
sudo nano /etc/systemd/system/uniqlo-alerter.service
```

```ini
[Unit]
Description=Uniqlo Sales Alerter
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/opt/uniqlo-sales-alerter
ExecStart=/opt/uniqlo-sales-alerter/.venv/bin/python -m uniqlo_sales_alerter
Restart=on-failure
RestartSec=30
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/opt/uniqlo-sales-alerter
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

> Change `User=pi` to your username.

**3. Start:**

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now uniqlo-alerter
```

**4. Manage:**

```bash
sudo systemctl status uniqlo-alerter   # check status
sudo journalctl -u uniqlo-alerter -f   # live logs
sudo systemctl restart uniqlo-alerter  # restart
```

</details>

## Preview Modes

Preview the deals locally, in the terminal or as an HTML report:

```bash
python -m uniqlo_sales_alerter --preview-cli    # terminal output
python -m uniqlo_sales_alerter --preview-html   # HTML report in browser (saved to ./reports)
python -m uniqlo_sales_alerter --config ~/alerter/config.yaml   # use another config file
```

The preview flags start the server as usual and add the preview channel *alongside* any configured channels: if email or Telegram is enabled, they still send. Like their env var equivalents (`PREVIEW_CLI` / `PREVIEW_HTML`), the flags are written to `config.yaml` at startup. You can also toggle previews in the web UI or `config.yaml`.

![HTML preview report](docs/img/html_preview.png)

<details>
<summary><strong>CLI preview example</strong></summary>

```
============================================================
  Uniqlo Sale Alert — 3 deal(s)
============================================================

  1. AIRism Baumwolle T-Shirt (oversized, Rundhals)
     €19.90 -> €3.90  (-80%)
     Color: BLAU
        XS  https://www.uniqlo.com/de/de/products/E465185-000/00?colorDisplayCode=64&sizeDisplayCode=002
         S  https://www.uniqlo.com/de/de/products/E465185-000/00?colorDisplayCode=64&sizeDisplayCode=003

  2. Ultra Light Down Jacke [WATCHED]
     €79.90 -> €29.90  (-63%)
     Color: SCHWARZ
         M  https://www.uniqlo.com/de/de/products/E482873-000/00?colorDisplayCode=09&sizeDisplayCode=004
         L  https://www.uniqlo.com/de/de/products/E482873-000/00?colorDisplayCode=09&sizeDisplayCode=005

  3. Souffle Yarn Pullover
     €39.90 -> €19.90  (-50%)
     Color: WEISS
         M  https://www.uniqlo.com/de/de/products/E476543-000/00?colorDisplayCode=01&sizeDisplayCode=004
```

</details>

## REST API

Swagger UI is at `/docs`.

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/health` | Health check |
| `GET` | `/settings` | Web UI (HTML) |
| `GET` | `/api/v1/sales` | Latest results (filterable by `gender`, `min_discount`) |
| `POST` | `/api/v1/sales/check` | Trigger an immediate check |
| `GET` | `/api/v1/products/{id}` | Look up a product in the latest results |
| `GET` | `/api/v1/products/{id}/verify` | Check a product ID exists in the Uniqlo catalogue |
| `GET` | `/api/v1/config` | Current config (secrets redacted) |
| `PUT` | `/api/v1/config` | Update config (save & reload; redacted `***` secrets are kept) |
| `GET` | `/actions/ignore/{id}` | Ignore a product |
| `GET` | `/actions/watch/{id}` | Watch a variant |
| `GET` | `/actions/unwatch/{id}` | Unwatch a variant (all variants of the product without `color`/`size`) |

## Development

```bash
pip install -e ".[dev]"
python -m pytest tests/ -v                                      # unit tests (offline)
python -m ruff check src/ tests/
python -m pytest tests/test_e2e_html_preview.py -m e2e -v       # live Uniqlo API checks
```

The settings-page script tests run the page's JavaScript in [Node.js](https://nodejs.org/) and are skipped when `node` isn't installed.

### How it works

The server uses Uniqlo's internal Commerce API (the same one their website uses). On each check it queries the country's sale listings (the `discount` and/or `limitedOffer` flags, plus Singapore's sale paths) in parallel, deduplicates the results, applies your filters, checks real-time stock for each variant, and builds direct URLs to purchasable items. A state file tracks which variants you've already seen, and at which price and stock level, so you only get notified about changes.

### Project structure

```
src/uniqlo_sales_alerter/
├── __main__.py              # CLI entry point
├── main.py                  # FastAPI app and lifespan
├── runtime.py               # Active config, scheduler, check/reload coordination
├── config.py                # YAML + env var config, country capabilities
├── settings_ui.py           # Renders the settings page
├── static/                  # Settings page (HTML/CSS/JS) and report CSS
├── api/routes.py            # REST endpoints and action links
├── clients/uniqlo.py        # Uniqlo Commerce API client
├── models/products.py       # API and sale-item models
├── services/
│   ├── sale_checker.py      # Check pipeline orchestration
│   ├── filters.py           # Filter predicates
│   ├── stock.py             # Real-time stock verification
│   ├── state.py             # Seen-variant state and change tags
│   └── enrichment.py        # Watched/ignored metadata lookup
└── notifications/
    ├── base.py              # Notifier protocol and shared formatting
    ├── console.py           # CLI preview
    ├── html_report.py       # HTML preview
    ├── telegram.py          # Telegram channel
    ├── email.py             # Email channel
    └── dispatcher.py        # Multi-channel dispatcher
```

## License

[MIT](LICENSE)
