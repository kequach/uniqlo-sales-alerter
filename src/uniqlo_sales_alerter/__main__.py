"""CLI entry point.

``python -m uniqlo_sales_alerter [--preview-cli | --preview-html] [--config PATH]``
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from uniqlo_sales_alerter.config import CONFIG_FILE_ENV, load_config
from uniqlo_sales_alerter.logging_setup import configure_logging

_HOST = "0.0.0.0"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m uniqlo_sales_alerter",
        description="Uniqlo Sales Alerter — monitors Uniqlo sales and sends notifications.",
    )
    preview = parser.add_mutually_exclusive_group()
    preview.add_argument(
        "--preview-cli",
        action="store_true",
        help="Also print matching deals to the terminal (same as PREVIEW_CLI=true).",
    )
    preview.add_argument(
        "--preview-html",
        action="store_true",
        help="Also write an HTML report and open it in the browser (same as PREVIEW_HTML=true).",
    )
    preview.add_argument(
        "--preview",
        action="store_true",
        help=argparse.SUPPRESS,  # pre-1.4 alias of --preview-cli
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        default=None,
        help=f"Path to config.yaml (default: ${CONFIG_FILE_ENV} or ./config.yaml).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """Parse the command line and run the server."""
    args = _parse_args(argv)
    configure_logging()
    if args.config:
        os.environ[CONFIG_FILE_ENV] = str(Path(args.config).resolve())
    if args.preview or args.preview_cli:
        os.environ.setdefault("PREVIEW_CLI", "true")
    elif args.preview_html:
        os.environ.setdefault("PREVIEW_HTML", "true")
    _run_server()


def _run_server() -> None:
    import uvicorn  # deferred so that ``--help`` stays fast

    uvicorn.run(
        "uniqlo_sales_alerter.main:app",
        host=_HOST,
        port=load_config().port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
