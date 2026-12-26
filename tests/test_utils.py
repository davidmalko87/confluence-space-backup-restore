# Tests for confluence_tool.utils
import json
import logging
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from confluence_tool import utils
from confluence_tool.utils import (
    StreamingJsonArray,
    format_size,
    load_json,
    sanitize_filename,
    save_json,
    storage_to_text,
)
from tests.old_backups import write_like_1_0_2


def test_format_size():
    assert format_size(0) == "0 B"
    assert format_size(512) == "512 B"
    assert format_size(1024) == "1.0 KB"
    assert format_size(1572864) == "1.5 MB"
    assert format_size(1073741824) == "1.0 GB"


def test_sanitize_filename():
    # replaces each of \ / : * ? " < > | with an underscore
    assert sanitize_filename('a/b:c*?"<>|d') == "a_b_c______d"
    assert sanitize_filename("normal.txt") == "normal.txt"
    assert sanitize_filename(r"a\b") == "a_b"
    assert sanitize_filename("a\tb.txt") == "a_b.txt"
    assert sanitize_filename("ends with dots.. ") == "ends with dots"


def test_long_filename_is_cut_but_keeps_its_extension():
    assert sanitize_filename("x" * 300 + ".docx") == "x" * 100 + ".docx"
    assert sanitize_filename("ї" * 300 + ".docx") == "ї" * 50 + ".docx"  # two bytes each
    assert len(sanitize_filename("See p. 5 " + "x" * 300)) == 100


def test_storage_to_text_strips_tags_and_entities():
    assert storage_to_text("<p>Hello <b>world</b></p>") == "Hello world"
    assert storage_to_text("a &amp; b &lt;c&gt;") == "a & b <c>"
    assert storage_to_text("") == ""


def test_storage_to_text_truncates():
    out = storage_to_text("<p>" + "x" * 500 + "</p>", limit=20)
    assert len(out) <= 20
    assert out.endswith("…")


def test_streaming_json_array_round_trips(tmp_path):
    path = tmp_path / "items.json"
    with StreamingJsonArray(str(path)) as out:
        out.append({"id": "1", "title": "a"})
        out.append({"id": "2", "title": "b"})
    assert out.count == 2
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == [{"id": "1", "title": "a"}, {"id": "2", "title": "b"}]


def test_streaming_json_array_empty_is_valid(tmp_path):
    path = tmp_path / "empty.json"
    with StreamingJsonArray(str(path)):
        pass
    assert json.loads(path.read_text(encoding="utf-8")) == []


def test_streaming_json_array_preserves_unicode(tmp_path):
    path = tmp_path / "u.json"
    with StreamingJsonArray(str(path)) as out:
        out.append({"title": "Привіт ✓ café"})
    assert json.loads(path.read_text(encoding="utf-8"))[0]["title"] == "Привіт ✓ café"


# ----------------------------------------------------------------------
# Texts with U+2028, U+2029 or U+0085. Up to 1.0.2 each of them broke the JSON.
# ----------------------------------------------------------------------

@pytest.mark.parametrize("char", ["\u2028", "\u2029", "\x85"])
def test_streaming_json_array_keeps_unicode_line_separators(tmp_path: Path, char: str) -> None:
    item = {f"key{char}": f"a{char}b", "list": [f"c{char}{char}d", {"deep": f"{char}e\n  f"}]}
    path = tmp_path / "items.json"
    with StreamingJsonArray(str(path)) as out:
        out.append(item)
        out.append({"id": "2"})
    assert json.loads(path.read_text(encoding="utf-8")) == [item, {"id": "2"}]


def test_file_damaged_by_an_older_version_is_repaired_while_reading(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    def items(char: str) -> list[dict]:
        return [
            {"id": "1", "body": f"<p>first{char}second</p>", f"k{char}": [f"{char}x{char}{char}"]},
            # What a repair could mistake for damage: quotes, a backslash before the
            # break, a genuine line break followed by two spaces, and braces.
            {"id": "2", "body": f'say \\"hi\\" \\{char}"\\\\',
             "code": 'if a:\n  b = "x"\n  ],\n  {'},
            {"id": "3", "body": "plain"},
        ]

    path = tmp_path / "pages.json"
    write_like_1_0_2(path, [i for char in "\u2028\u2029\x85" for i in items(char)])
    on_disk = path.read_bytes()
    with pytest.raises(ValueError, match="control character"):
        json.loads(path.read_text(encoding="utf-8"))
    # Which of the three characters it was is lost, so all come back as U+2028.
    assert load_json(str(path)) == items("\u2028") * 3
    [warning] = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "pages.json" in warning
    assert path.read_bytes() == on_disk


@pytest.mark.parametrize("text", [
    '[\n  {"a": "cut off',
    '[\n  {"a": "one\nline break that this tool never wrote"}\n]\n',
    '[\n  {"a": "x\n  y"},\n  {"b": }\n]\n',
])
def test_file_damaged_in_another_way_stays_unreadable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, text: str,
) -> None:
    path = tmp_path / "pages.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        load_json(str(path))
    assert caplog.records == []


def test_half_an_emoji_does_not_stop_the_writers(tmp_path: Path) -> None:
    """Some programs cut texts in the middle of a character; UTF-8 can't store that."""
    item = {"title": "a\ud83d", "body": "\U0001f600 Привіт"}
    path = str(tmp_path / "items.json")
    with StreamingJsonArray(path) as out:
        out.append({"id": "Їжак"})
        out.append(item)
    assert load_json(path) == [{"id": "Їжак"}, item]
    save_json(item, path)
    assert load_json(path) == item
    assert sanitize_filename("a\ud83d.x\ude00") == "a_.x_"


def test_failed_write_keeps_the_old_file(tmp_path, monkeypatch):
    def full(_):
        raise OSError(28, "No space left on device")

    path = str(tmp_path / "state.json")
    save_json({"a": 1}, path)
    with pytest.raises(TypeError):
        save_json({"a": 2, "b": object()}, path)
    monkeypatch.setattr(utils.os, "fsync", full)
    with pytest.raises(OSError):
        save_json({"a": 2}, path)
    assert load_json(path) == {"a": 1}


@pytest.mark.parametrize(("times", "works"), [(3, True), (1000, False)])
def test_write_waits_for_a_locked_file(tmp_path, monkeypatch, times, works):
    calls = []

    def locked(src, dst, real=os.replace):
        calls.append(dst)
        if len(calls) <= times:
            raise PermissionError(5, "Access is denied", dst)
        real(src, dst)

    monkeypatch.setattr(utils.time, "sleep", lambda _: None)
    monkeypatch.setattr(utils.os, "replace", locked)
    path = str(tmp_path / "state.json")
    if works:
        save_json([1], path)
        assert load_json(path) == [1]
    else:
        with pytest.raises(PermissionError):
            save_json([1], path)


@pytest.mark.parametrize("show", [utils.info, utils.ok, utils.warn, utils.error, utils.section])
@pytest.mark.parametrize("message", [
    "Backed up 'DOCS' -> D:/backups[prod]/DOCS_1",
    "HTTP 404: no space [/spaces/DOCS] here",
    "folder D:\\backups\\",
    "label :warning: at 10:100:00",
])
def test_message_is_shown_as_it_is(
    capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch, show: Callable, message: str,
) -> None:
    """With the optional rich, text in brackets vanished or ended the menu with an error."""
    monkeypatch.setattr(utils, "_RICH_UNICODE", utils._HAVE_RICH)
    show(message)
    shown = capsys.readouterr()
    assert message in shown.out + shown.err
