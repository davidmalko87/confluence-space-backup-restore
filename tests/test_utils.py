# Tests for confluence_tool.utils
import json
import os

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


def test_failed_write_keeps_the_old_file(tmp_path):
    path = str(tmp_path / "state.json")
    save_json({"a": 1}, path)
    with pytest.raises(TypeError):
        save_json({"a": 2, "b": object()}, path)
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
