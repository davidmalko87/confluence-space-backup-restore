# Tests for confluence_tool.export: the CSV files and what happens with an unusable backup
import csv
from collections.abc import Callable
from pathlib import Path

import pytest

from confluence_tool import menu
from confluence_tool.config import ConfluenceConfig
from confluence_tool.export import EXPORTED_FILES
from tests.fake_confluence import FakeConfluence


@pytest.fixture
def folder(wiki: FakeConfluence, backup: Callable) -> Path:
    """A backup with two pages, a blog post, a comment and an attachment."""
    page = wiki.add_page("SRC", "One", "<p>Body <b>one</b></p>")
    wiki.add_page("SRC", "News", "<p>Hi</p>", kind="blogposts")
    wiki.add_comment(page, "<p>A comment</p>")
    wiki.add_attachment(page, "a.txt", b"abc")
    return Path(backup())


def rows(folder: Path, name: str) -> list[dict[str, str]]:
    with open(folder / "csv_export" / name, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def test_export_writes_every_item(folder: Path, run_cli: Callable) -> None:
    before = {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    assert run_cli("--export-csv", str(folder)) == 0
    assert [(r["Title"], r["BodyPreview"]) for r in rows(folder, "pages.csv")] == [
        ("Source Home", "Welcome"), ("One", "Body one")]
    assert [r["Title"] for r in rows(folder, "blogposts.csv")] == ["News"]
    assert [r["BodyPreview"] for r in rows(folder, "comments.csv")] == ["A comment"]
    assert [(r["Filename"], r["FileSize"]) for r in rows(folder, "attachments.csv")] == [
        ("a.txt", "3")]
    assert {p: p.read_bytes() for p in before} == before


def test_half_an_emoji_does_not_stop_the_export(
    wiki: FakeConfluence, backup: Callable, run_cli: Callable,
) -> None:
    wiki.add_page("SRC", "a\ud83d", "<p>b\ud83d</p>")
    folder = Path(backup())
    assert run_cli("--export-csv", str(folder)) == 0
    assert rows(folder, "pages.csv")[1]["Title"] == "a?"


def test_mistyped_folder_is_an_error_and_is_not_created(
    tmp_path: Path, run_cli: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    missing = tmp_path / "DOSC_20260602_091819"
    assert run_cli("--export-csv", str(missing)) == 1
    assert missing.name in caplog.text
    assert not missing.exists()


@pytest.mark.parametrize("name", ["manifest.json", *EXPORTED_FILES])
@pytest.mark.parametrize("gone", [False, True])
def test_damaged_backup_is_not_exported_as_an_empty_one(
    folder: Path, run_cli: Callable, caplog: pytest.LogCaptureFixture, name: str, gone: bool,
) -> None:
    if gone:
        (folder / name).unlink()
    else:
        (folder / name).write_text('[{"id": "1"', encoding="utf-8")
    assert run_cli("--export-csv", str(folder)) == 1
    assert Path(name).name in caplog.text
    assert not (folder / "csv_export").exists()


def test_export_from_a_backup_without_attachments(
    wiki: FakeConfluence, backup: Callable, run_cli: Callable, config: ConfluenceConfig,
) -> None:
    config.include_attachments = config.include_comments = config.include_blogposts = False
    folder = Path(backup())
    assert run_cli("--export-csv", str(folder)) == 0
    assert (len(rows(folder, "pages.csv")), rows(folder, "attachments.csv")) == (1, [])


def test_csv_that_is_open_in_another_program_is_reported(
    folder: Path, run_cli: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    (folder / "csv_export" / "pages.csv").mkdir(parents=True)  # can't be written, like in Excel
    assert run_cli("--export-csv", str(folder)) == 1
    assert "pages.csv" in caplog.text


@pytest.mark.parametrize("option", ["5", "6"])
def test_menu_shows_a_damaged_backup_as_an_error(
    folder: Path, config: ConfluenceConfig, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture, option: str,
) -> None:
    (folder / "pages.json").write_text('[{"id": "1"', encoding="utf-8")
    answers = iter([option, "1", "", "0"])
    monkeypatch.setattr("builtins.input", lambda *_: next(answers))
    menu.run_menu(config)
    assert "pages.json" in capsys.readouterr().err
