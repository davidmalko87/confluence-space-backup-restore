# Backup against a fake Confluence. A restore can only bring back what the backup holds.
import json
import logging
from collections.abc import Callable
from pathlib import Path

import pytest

from confluence_tool import manifest, menu
from confluence_tool.backup import cleanup_incomplete, list_backups
from confluence_tool.config import ConfluenceConfig
from tests.fake_confluence import FakeConfluence


def load(folder: str, name: str) -> list | dict:
    return json.loads(Path(folder, name).read_text(encoding="utf-8"))


def test_every_page_is_saved(wiki: FakeConfluence, backup: Callable) -> None:
    wiki.page_limit = 10
    for n in range(35):
        wiki.add_page("SRC", f"Page {n}")
    assert len(load(backup(), "pages.json")) == 36  # and the homepage


def test_an_empty_page_of_results_is_not_the_end(wiki: FakeConfluence, backup: Callable) -> None:
    wiki.empty_first_page = True
    page = wiki.add_page("SRC", "One")
    wiki.add_comment(page, "<p>Hi</p>")
    folder = backup()
    assert len(load(folder, "pages.json")) == 2
    assert len(load(folder, "comments/footer.json")) == 1


@pytest.mark.parametrize("path", [
    r"/pages/\d+/attachments$", r"/pages/\d+/footer-comments$", r"/pages/\d+/labels$",
    r"/pages/\d+/properties$", "/restriction/byOperation$", "/download$",
])
def test_backup_with_a_gap_says_so(
    wiki: FakeConfluence, run_cli: Callable, config: ConfluenceConfig,
    caplog: pytest.LogCaptureFixture, path: str,
) -> None:
    caplog.set_level(logging.INFO, logger="confluence_tool")
    page = wiki.add_page("SRC", "One")
    wiki.add_attachment(page, "a.txt", b"a")
    wiki.fail("GET", path, status=500, times=99)
    assert run_cli("--backup", "SRC") == 1
    [entry] = list_backups(config.backup_root)
    assert entry["complete"] is False
    assert manifest.read(Path(entry["dir"]))["not_read"]
    assert run_cli("--validate", entry["dir"]) == 1


def test_complete_backup(wiki: FakeConfluence, run_cli: Callable, config: ConfluenceConfig) -> None:
    wiki.add_attachment(wiki.add_page("SRC", "One"), "a.txt", b"a")
    assert run_cli("--backup", "SRC") == 0
    [entry] = list_backups(config.backup_root)
    assert entry["complete"] is True
    assert run_cli("--validate", entry["dir"]) == 0


def test_one_unreadable_space_does_not_stop_the_others(
    wiki: FakeConfluence, run_cli: Callable, config: ConfluenceConfig,
) -> None:
    other = wiki.add_space("OTHER")
    wiki.fail("GET", f"/spaces/{other['id']}/pages$", status=500, times=3)
    assert run_cli("--backup", "OTHER,SRC") == 1
    assert [b["space_key"] for b in list_backups(config.backup_root) if b["complete"]] == ["SRC"]


def test_cleanup_keeps_a_backup_that_only_has_gaps(
    wiki: FakeConfluence, backup: Callable, config: ConfluenceConfig,
) -> None:
    wiki.fail("GET", "/labels$", status=500, times=3)
    folder = backup()
    unfinished = Path(config.backup_root, "SRC_20260101_000000")
    unfinished.mkdir()
    assert cleanup_incomplete(config.backup_root) == [str(unfinished)]
    assert Path(folder).exists()


def test_restore_warns_about_the_gaps(
    wiki: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    wiki.fail("GET", "/labels$", status=500, times=3)
    folder = backup()
    caplog.clear()
    restore(folder)
    assert "could not be read when this backup was made" in caplog.text


def test_inspect_menu_shows_the_statistics(
    wiki: FakeConfluence, backup: Callable, config: ConfluenceConfig,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    backup()
    answers = iter(["6", "1", "", "0"])  # inspect, first backup, Enter, exit
    monkeypatch.setattr("builtins.input", lambda *_: next(answers))
    menu.run_menu(config)
    out = capsys.readouterr().out
    assert "SRC" in out and "current" in out
