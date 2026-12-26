# conftest.py — Shared fixtures for the end-to-end tests
# Author: David Malko
# Date: 2026-12-26
# Version: 1.0.4

"""Fixtures that run the real backup and restore code against `FakeConfluence`."""

import logging
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from confluence_tool import cli
from confluence_tool.api_client import ConfluenceClient
from confluence_tool.auth import build_session
from confluence_tool.backup import BackupManager
from confluence_tool.config import ConfluenceConfig
from confluence_tool.restore import RestoreManager
from tests.fake_confluence import FakeConfluence


@pytest.fixture
def wiki(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeConfluence]:
    """A running fake Confluence with a source space called SRC."""
    monkeypatch.setattr("confluence_tool.api_client.time.sleep", lambda *_: None)
    server = FakeConfluence()
    server.users["acc-ann"] = "Ann Source"
    server.add_space("SRC", "Source")
    yield server
    server.close()


@pytest.fixture
def waits(wiki: FakeConfluence, monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The pauses that the client makes, in seconds, without the ones of 0."""
    asked: list[float] = []
    monkeypatch.setattr(
        "confluence_tool.api_client.time.sleep", lambda s: asked.append(s) if s else None,
    )
    return asked


@pytest.fixture
def config(wiki: FakeConfluence, tmp_path: Path) -> ConfluenceConfig:
    """Settings that point the tool at the fake server."""
    return ConfluenceConfig(
        confluence_url=f"{wiki.url}/wiki", email="me@example.com", api_token="t",
        backup_root=str(tmp_path / "backups"), api_delay=0, read_timeout=5, max_retries=3,
    )


@pytest.fixture
def client(config: ConfluenceConfig) -> ConfluenceClient:
    """The tool's own HTTP client."""
    return ConfluenceClient(build_session(config), config.confluence_url, config)


@pytest.fixture
def backup(client: ConfluenceClient, config: ConfluenceConfig) -> Callable[[], str]:
    """Back up SRC and return the backup folder."""
    return lambda: BackupManager(client, config).backup_space("SRC")


@pytest.fixture
def restore(client: ConfluenceClient, config: ConfluenceConfig) -> Callable[..., bool]:
    """Restore a backup folder.

    A new `RestoreManager` per call is what a second run of the program sees:
    only the files the first run left on disk.
    """
    def run(folder: str, target: str = "DST", dry_run: bool = False, **options: object) -> bool:
        return RestoreManager(client, config, dry_run=dry_run).restore(folder, target, **options)
    return run


@pytest.fixture
def run_cli(
    config: ConfluenceConfig, monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., int]:
    """Run the command line and return its exit code."""
    monkeypatch.setattr(cli, "load_config", lambda _: config)
    monkeypatch.setattr(
        cli, "setup_logging", lambda **_: logging.getLogger("confluence_tool"),
    )
    return lambda *args: cli.main(list(args))
