"""Logging setup shared by the CLI entry point and the ASGI app."""

from __future__ import annotations

import logging

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_QUIET_LOGGERS = ("curl_cffi", "apscheduler")


def configure_logging(level: int = logging.INFO) -> None:
    """Configure root logging (once) and quieten chatty third-party loggers."""
    logging.basicConfig(level=level, format=LOG_FORMAT)
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
