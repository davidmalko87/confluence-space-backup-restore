# Backup against a fake Confluence. A restore can only bring back what the backup holds.
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from confluence_tool import manifest, menu
from confluence_tool.backup import cleanup_incomplete, list_backups
from confluence_tool.config import ConfluenceConfig
from tests.fake_confluence import FakeConfluence
from tests.old_backups import as_made_by_1_0_2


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


@pytest.mark.parametrize(("comments", "complete"), [(5, False), (3, True)])
def test_list_that_goes_round_in_circles_is_a_gap(
    wiki: FakeConfluence, run_cli: Callable, config: ConfluenceConfig,
    monkeypatch: pytest.MonkeyPatch, comments: int, complete: bool,
) -> None:
    """https://jira.atlassian.com/browse/CONFCLOUD-81834: the same cursor comes again."""
    config.page_size = 2
    page = wiki.add_page("SRC", "One")
    for n in range(comments):
        wiki.add_comment(page, f"<p>{n}</p>")
    page_of = wiki._page_of

    def stuck(rows: list[dict], one: dict[str, str]) -> dict:
        answer = page_of(rows, one)
        if one.get("cursor") == "2":
            answer["_links"] = {"next": "/wiki/x?limit=2&cursor=2"}
        return answer

    monkeypatch.setattr(wiki, "_page_of", stuck)
    assert run_cli("--backup", "SRC") == (0 if complete else 1)
    [entry] = list_backups(config.backup_root)
    assert entry["complete"] is complete


@pytest.mark.parametrize("fault", [
    {"status": 500}, {"status": 403}, {"status": 200, "body": b"<html>Please sign in</html>"},
    {"status": 200, "body": b""}, {"drop": True},
], ids=["500", "403", "web page", "empty", "lost"])
@pytest.mark.parametrize("path", [
    r"/pages/\d+/attachments$", r"/pages/\d+/footer-comments$", r"/pages/\d+/labels$",
    r"/pages/\d+/inline-comments$", r"/pages/\d+/properties$", "/restriction/byOperation$",
    "/download$", r"/spaces/\d+/permissions$", r"/spaces/\d+/labels$", r"/spaces/\d+/properties$",
])
def test_backup_with_a_gap_says_so(
    wiki: FakeConfluence, run_cli: Callable, config: ConfluenceConfig,
    caplog: pytest.LogCaptureFixture, path: str, fault: dict[str, Any],
) -> None:
    caplog.set_level(logging.INFO, logger="confluence_tool")
    page = wiki.add_page("SRC", "One")
    wiki.add_attachment(page, "a.txt", b"a")
    wiki.fail("GET", path, times=99, **fault)
    assert run_cli("--backup", "SRC") == 1
    [entry] = list_backups(config.backup_root)
    assert entry["complete"] is False
    assert manifest.read(Path(entry["dir"]))["not_read"]
    assert run_cli("--validate", entry["dir"]) == 1


def test_wrong_file_is_a_gap_and_not_a_file(
    wiki: FakeConfluence, run_cli: Callable, config: ConfluenceConfig,
) -> None:
    """The restore would upload the sign-in page of a proxy as report.pdf."""
    page = wiki.add_page("SRC", "One")
    att_id = wiki.add_attachment(page, "report.pdf", b"%PDF-1.7 and so on")
    wiki.fail("GET", "^/media/", status=200, body=b"<html>Please sign in</html>", times=99)
    assert run_cli("--backup", "SRC") == 1
    [entry] = list_backups(config.backup_root)
    assert att_id in str(manifest.read(Path(entry["dir"]))["not_read"])
    assert [p for p in Path(entry["dir"], "attachments").rglob("*") if p.is_file()] == []


def test_complete_backup(wiki: FakeConfluence, run_cli: Callable, config: ConfluenceConfig) -> None:
    wiki.add_attachment(wiki.add_page("SRC", "One"), "a.txt", b"a")
    assert run_cli("--backup", "SRC") == 0
    [entry] = list_backups(config.backup_root)
    assert entry["complete"] is True
    assert run_cli("--validate", entry["dir"]) == 0


@pytest.mark.parametrize("fault", [
    {"status": 500}, {"drop": True}, {"cut": 10}, {"status": 200, "body": b"<html>"},
], ids=["500", "lost", "cut off", "web page"])
def test_one_unreadable_space_does_not_stop_the_others(
    wiki: FakeConfluence, run_cli: Callable, config: ConfluenceConfig,
    caplog: pytest.LogCaptureFixture, fault: dict[str, Any],
) -> None:
    other = wiki.add_space("OTHER")
    wiki.fail("GET", f"/spaces/{other['id']}/pages$", times=3, **fault)
    assert run_cli("--backup", "OTHER,SRC") == 1
    assert "Backup of 'OTHER' failed" in caplog.text
    assert [b["space_key"] for b in list_backups(config.backup_root) if b["finished"]] == ["SRC"]
    assert [b["space_key"] for b in list_backups(config.backup_root) if b["complete"]] == ["SRC"]


def test_backup_menu_survives_a_lost_connection(
    wiki: FakeConfluence, config: ConfluenceConfig, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    other = wiki.add_space("OTHER")
    wiki.fail("GET", f"/spaces/{other['id']}/pages$", drop=True, times=3)
    answers = iter(["1", "OTHER,SRC", "", "0"])
    monkeypatch.setattr("builtins.input", lambda *_: next(answers))
    menu.run_menu(config)
    shown = capsys.readouterr()
    assert "Backup error for 'OTHER'" in shown.err
    assert "Backed up 'SRC'" in shown.out


def test_backup_stops_soon_if_the_line_is_dead(
    wiki: FakeConfluence, run_cli: Callable, config: ConfluenceConfig,
) -> None:
    """With the default settings every lost request takes half a minute."""
    for n in range(30):
        wiki.add_attachment(wiki.add_page("SRC", f"Page {n}"), "a.txt", b"a")
    wiki.fail("GET", "/(attachments|labels|current|download|byOperation)$", drop=True, times=9999)
    assert run_cli("--backup", "SRC") == 1
    assert len(wiki.calls) < 20
    assert [b["finished"] for b in list_backups(config.backup_root)] == [False]
    # The same if it dies while files are downloaded.
    wiki.failures[0].pattern = "/(labels|current|download|byOperation)$"
    wiki.calls.clear()
    assert run_cli("--backup", "SRC") == 1
    assert len(wiki.calls) < 20


def test_backup_stops_soon_if_a_proxy_answers_everything(
    wiki: FakeConfluence, run_cli: Callable, config: ConfluenceConfig, waits: list[float],
) -> None:
    """It wants a new sign-in. Half a minute for every request would take days."""
    for n in range(30):
        wiki.add_page("SRC", f"Page {n}")
    wiki.fail("GET", "/(attachments|labels|current|byOperation)$", status=200,
              body=b"<html>Please sign in</html>", times=9999)
    assert run_cli("--backup", "SRC") == 1
    assert len(wiki.calls) < 20
    assert len(waits) < 10
    assert [b["finished"] for b in list_backups(config.backup_root)] == [False]


def test_full_disk_is_reported(
    wiki: FakeConfluence, run_cli: Callable, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def full(*_: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("confluence_tool.backup.save_json", full)
    assert run_cli("--backup", "SRC") == 1
    assert "Backup of 'SRC' failed" in caplog.text and "No space left" in caplog.text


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


# ----------------------------------------------------------------------
# Texts with U+2028, U+2029 or U+0085, which come with text pasted from a PDF
# ----------------------------------------------------------------------

@pytest.fixture
def pasted(wiki: FakeConfluence) -> Callable[[str], None]:
    """Fill SRC with content that holds a certain character everywhere."""
    def fill(char: str) -> None:
        page = wiki.add_page("SRC", f"Minutes{char}May", f"<p>from a PDF:{char}line 2</p>")
        wiki.add_page("SRC", f"News{char}", f"<p>{char}</p>", kind="blogposts")
        wiki.add_comment(page, f"<p>a{char}b</p>")
        wiki.add_attachment(page, f"scan{char}1.pdf", b"%PDF")
        wiki.content[page]["labels"].append({"prefix": "global", "name": f"x{char}y"})
        wiki.content[page]["properties"].append({"key": "note", "value": f"x{char}y"})
    return fill


def assert_pasted_is_restored(wiki: FakeConfluence, char: str) -> None:
    page = wiki.titled("DST", f"Minutes{char}May")
    assert page["body"].endswith(f"<p>from a PDF:{char}line 2</p>")
    assert wiki.titled("DST", f"News{char}", "blogposts")["body"].endswith(f"<p>{char}</p>")
    assert page["footer-comments"][0]["text"].endswith(f"<p>a{char}b</p>")
    assert [a["title"] for a in page["attachments"]] == [f"scan{char}1.pdf"]
    assert page["labels"] == [{"prefix": "global", "name": f"x{char}y"}]
    assert {"key": "note", "value": f"x{char}y"} in page["properties"]


@pytest.mark.parametrize("char", ["\u2028", "\u2029", "\x85"])
def test_unicode_line_separators_come_back(
    wiki: FakeConfluence, pasted: Callable, run_cli: Callable, config: ConfluenceConfig, char: str,
) -> None:
    pasted(char)
    assert run_cli("--backup", "SRC") == 0
    folder = list_backups(config.backup_root)[0]["dir"]
    for path in Path(folder).rglob("*.json"):
        json.loads(path.read_text(encoding="utf-8"))
    assert run_cli("--validate", folder) == 0
    assert run_cli("--export-csv", folder) == 0
    assert run_cli("--restore", folder, "--target-key", "DST") == 0
    assert_pasted_is_restored(wiki, char)


@pytest.mark.parametrize("char", ["\u2028", "\u2029", "\x85"])
def test_backup_that_1_0_2_damaged_can_be_used(
    wiki: FakeConfluence, pasted: Callable, backup: Callable, run_cli: Callable,
    caplog: pytest.LogCaptureFixture, char: str,
) -> None:
    pasted(char)
    folder = backup()
    as_made_by_1_0_2(folder)
    files = {p: p.read_bytes() for p in Path(folder).rglob("*") if p.is_file()}
    with pytest.raises(ValueError):
        load(folder, "pages.json")

    caplog.clear()
    assert run_cli("--validate", folder) == 0
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    for name in ("pages.json", "blogposts.json", "attachments.json", "footer.json", "labels.json",
                 "content_properties.json"):
        assert len([w for w in warned if name in w]) == 1, name

    assert run_cli("--export-csv", folder) == 0
    assert run_cli("--restore", folder, "--target-key", "DST") == 0
    assert_pasted_is_restored(wiki, "\u2028")
    assert {p: p.read_bytes() for p in files} == files


def test_wrong_download_in_a_backup_of_1_0_2_is_not_restored(
    wiki: FakeConfluence, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """It saved the sign-in page of a proxy as a contract, with the checksum of that page."""
    page = wiki.add_page("SRC", "One")
    wiki.add_attachment(page, "contract.pdf", b"%PDF 0123456789")
    folder = backup()
    [file] = Path(folder, "attachments").rglob("*_contract.pdf")
    file.write_bytes(b"<html>")
    as_made_by_1_0_2(folder)
    caplog.clear()
    assert run_cli("--restore", folder, "--target-key", "DST") == 1
    assert "6 bytes instead of the 15 that Confluence reported" in caplog.text
    assert wiki.titled("DST", "One")["attachments"] == []


def test_backup_that_1_0_2_called_complete_although_a_file_is_missing(
    wiki: FakeConfluence, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    page = wiki.add_page("SRC", "One")
    att_id = wiki.add_attachment(page, "contract.pdf", b"%PDF")
    wiki.add_attachment(page, "ok.txt", b"fine")
    wiki.fail("GET", f"/{att_id}/download$", status=500, times=3)
    folder = backup()
    as_made_by_1_0_2(folder)
    assert manifest.is_complete(Path(folder))
    caplog.clear()
    assert run_cli("--validate", folder) == 1
    assert att_id in caplog.text
    caplog.clear()
    assert run_cli("--restore", folder, "--target-key", "DST") == 1
    assert "contract.pdf" in caplog.text and "  1 attachments\n" in caplog.text
    assert "The backup itself" not in caplog.text  # it doesn't know about the gap
    assert [a["title"] for a in wiki.titled("DST", "One")["attachments"]] == ["ok.txt"]
