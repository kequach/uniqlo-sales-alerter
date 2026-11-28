"""Tests for the ``python -m uniqlo_sales_alerter`` command line."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from uniqlo_sales_alerter import __main__ as cli
from uniqlo_sales_alerter.config import CONFIG_FILE_ENV


@pytest.fixture()
def environ(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A throwaway copy of ``os.environ`` so the CLI's env writes can't leak."""
    env = dict(os.environ)
    env.pop("PREVIEW_CLI", None)
    env.pop("PREVIEW_HTML", None)
    monkeypatch.setattr(os, "environ", env)
    monkeypatch.setattr(cli, "_run_server", MagicMock())
    return env


class TestCli:
    def test_config_flag_sets_config_file(self, environ: dict[str, str], tmp_path: Path):
        custom = tmp_path / "custom.yaml"
        cli.main(["--config", str(custom)])
        assert environ[CONFIG_FILE_ENV] == str(custom.resolve())
        cli._run_server.assert_called_once_with()

    @pytest.mark.parametrize("flag,variable", [
        ("--preview-cli", "PREVIEW_CLI"),
        ("--preview", "PREVIEW_CLI"),
        ("--preview-html", "PREVIEW_HTML"),
    ])
    def test_preview_flags(self, environ: dict[str, str], flag: str, variable: str):
        cli.main([flag])
        assert environ[variable] == "true"

    def test_preview_flags_are_mutually_exclusive(self, environ: dict[str, str]):
        with pytest.raises(SystemExit):
            cli.main(["--preview-cli", "--preview-html"])
