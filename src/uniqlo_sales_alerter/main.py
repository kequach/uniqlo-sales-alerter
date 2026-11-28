"""ASGI application: FastAPI app, lifespan wiring, and the web pages."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.responses import HTMLResponse

from uniqlo_sales_alerter import __version__
from uniqlo_sales_alerter.api.routes import actions_router, get_runtime, redact_secrets, router
from uniqlo_sales_alerter.config import AppConfig, config_path, load_config, save_config
from uniqlo_sales_alerter.logging_setup import configure_logging
from uniqlo_sales_alerter.runtime import Runtime
from uniqlo_sales_alerter.settings_ui import build_settings_page

configure_logging()
logger = logging.getLogger(__name__)


def _persist_startup_config(config: AppConfig) -> None:
    """Write the env-merged config back to disk, tolerating read-only files.

    A read-only ``config.yaml`` (e.g. a ``:ro`` Docker mount) is a valid
    setup: the alerter runs with the loaded settings, but changes made in
    the web UI cannot be saved.
    """
    try:
        save_config(config)
    except OSError as exc:
        logger.warning(
            "Could not write %s (%s) — continuing with the loaded settings; "
            "changes made in the web UI cannot be saved",
            config_path(), exc,
        )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Load the config, start the runtime (scheduler + startup check), clean up on exit."""
    config = load_config()
    _persist_startup_config(config)

    runtime = await Runtime.create(config)
    app.state.runtime = runtime
    runtime.start()
    logger.info("Settings UI: http://localhost:%d/settings", config.port)
    try:
        yield
    finally:
        await runtime.shutdown()
        logger.info("Scheduler stopped")


app = FastAPI(
    title="Uniqlo Sales Alerter",
    description="Monitors Uniqlo sales and surfaces deals matching your criteria.",
    version=__version__,
    lifespan=lifespan,
)

app.include_router(router)
app.include_router(actions_router)


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness probe (used by the Docker healthcheck)."""
    return {"status": "ok"}


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(runtime: Runtime = Depends(get_runtime)) -> HTMLResponse:
    """Serve the configuration web UI."""
    return HTMLResponse(build_settings_page(redact_secrets(runtime.config.model_dump())))
