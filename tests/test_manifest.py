# Tests for confluence_tool.manifest
import json
import zipfile
from pathlib import Path

import pytest

from confluence_tool import manifest
from tests.old_backups import write_like_1_0_2


def _make_backup(tmp_path: Path) -> Path:
    (tmp_path / "pages.json").write_text('[{"id":"1"}]', encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.bin").write_bytes(b"hello")
    return tmp_path


def test_build_write_read_validate_clean(tmp_path):
    bdir = _make_backup(tmp_path)
    man = manifest.build(bdir, "DEMO", tool_version="1.0.0", counts={"pages": 1})
    manifest.write(man, bdir)
    assert manifest.is_complete(bdir)
    ok, issues = manifest.validate(bdir)
    assert ok and issues == []
    # the manifest indexes both files, not itself
    paths = {f["path"] for f in man["files"]}
    assert paths == {"pages.json", "sub/a.bin"}


def test_validate_detects_size_change(tmp_path):
    bdir = _make_backup(tmp_path)
    manifest.write(manifest.build(bdir, "DEMO", tool_version="1.0.0"), bdir)
    (bdir / "pages.json").write_text('[{"id":"1"},{"id":"2"}]', encoding="utf-8")
    ok, issues = manifest.validate(bdir)
    assert not ok
    assert any("size" in i for i in issues)


def test_validate_detects_sha256_tamper(tmp_path):
    bdir = _make_backup(tmp_path)
    manifest.write(manifest.build(bdir, "DEMO", tool_version="1.0.0"), bdir)
    # same byte length, different content -> must be caught by sha256, not size
    (bdir / "pages.json").write_text('[{"id":"9"}]', encoding="utf-8")
    ok, issues = manifest.validate(bdir)
    assert not ok
    assert any("sha256" in i for i in issues)


def test_validate_missing_manifest(tmp_path):
    ok, issues = manifest.validate(tmp_path)
    assert not ok
    assert any("No manifest" in i for i in issues)


@pytest.mark.parametrize("content", ["", "{", "[1]", '"x"', "null"])
def test_damaged_manifest_counts_as_none(tmp_path: Path, content: str) -> None:
    (tmp_path / "manifest.json").write_text(content)
    assert manifest.read(tmp_path) is None
    assert manifest.validate(tmp_path)[0] is False


def test_attachment_called_log_is_part_of_the_backup(tmp_path: Path) -> None:
    file = tmp_path / "attachments" / "1" / "att1_catalina.log"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"ERROR something broke")
    manifest.write(manifest.build(tmp_path, "DEMO", tool_version="1.0.3"), tmp_path)
    assert manifest.validate(tmp_path) == (True, [])
    file.write_bytes(b"ERROR something else!")
    assert manifest.validate(tmp_path)[0] is False
    file.unlink()
    assert manifest.validate(tmp_path) == (
        False, ["missing file: attachments/1/att1_catalina.log"])


# ----------------------------------------------------------------------
# A file can be exactly what the backup wrote and still be of no use
# ----------------------------------------------------------------------

def test_file_that_is_no_json_fails_although_its_checksum_fits(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    (tmp_path / "comments").mkdir()
    (tmp_path / "comments" / "footer.json").write_text('[\n  {"id": "1", "a": \n', encoding="utf-8")
    manifest.write(manifest.build(tmp_path, "DEMO", tool_version="1.0.2"), tmp_path)
    ok, [issue] = manifest.validate(tmp_path)
    assert not ok
    assert "comments/footer.json" in issue
    assert caplog.records == []


def test_file_that_can_be_repaired_is_only_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    write_like_1_0_2(tmp_path / "pages.json", [{"id": "1", "title": "a\u2028b"}])
    manifest.write(manifest.build(tmp_path, "DEMO", tool_version="1.0.2"), tmp_path)
    assert manifest.validate(tmp_path) == (True, [])
    [record] = caplog.records
    assert record.levelname == "WARNING" and "pages.json" in record.getMessage()


def test_attached_file_does_not_have_to_be_json(tmp_path: Path) -> None:
    (tmp_path / "attachments" / "1").mkdir(parents=True)
    (tmp_path / "attachments" / "1" / "att1_draft.json").write_text("{not finished")
    manifest.write(manifest.build(tmp_path, "DEMO", tool_version="1.0.3"), tmp_path)
    assert manifest.validate(tmp_path) == (True, [])


# ----------------------------------------------------------------------
# Attachments that are in the index, but not on the disk
# ----------------------------------------------------------------------

def _with_attachment(folder: Path, size: int | None, data: bytes | None) -> None:
    """Write a backup with one attachment in its index and maybe its file."""
    att = {"id": "att7", "title": "a.pdf"} | ({} if size is None else {"fileSize": size})
    (folder / "attachments.json").write_text(json.dumps([{"contentId": "1", "attachment": att}]))
    if data is not None:
        (folder / "attachments" / "1").mkdir(parents=True)
        (folder / "attachments" / "1" / "att7_a.pdf").write_bytes(data)


@pytest.mark.parametrize(("size", "data", "problem"), [
    (4, b"%PDF", None),
    (None, b"%PDF", None),
    (0, b"%PDF", None),
    (4, None, "file of attachment att7 on content 1"),
    (1000, b"%PDF", "attachments/1/att7_a.pdf"),
])
@pytest.mark.parametrize("listed", [True, False])
def test_validate_compares_the_files_with_the_index(
    tmp_path: Path, size: int | None, data: bytes | None, problem: str | None, listed: bool,
) -> None:
    """1.0.2 called a backup complete even if a download had failed."""
    _with_attachment(tmp_path, size, data)
    man = manifest.build(tmp_path, "DEMO", tool_version="1.0.2")
    if not listed:  # 1.0.2 left files called *.log out
        man["files"] = [f for f in man["files"] if not f["path"].startswith("attachments/")]
    manifest.write(man, tmp_path)
    ok, issues = manifest.validate(tmp_path)
    assert ok is (problem is None)
    assert len(issues) == (0 if ok else 1)
    assert ok or problem in issues[0]


def test_missing_attachment_is_reported_once(tmp_path: Path) -> None:
    _with_attachment(tmp_path, 4, None)
    gap = manifest.attachment_gap("att7", "1")
    man = manifest.build(tmp_path, "DEMO", tool_version="1.0.3", not_read=[gap])
    manifest.write(man, tmp_path)
    assert [i for i in manifest.validate(tmp_path)[1] if "att7" in i] == [
        f"not read during the backup: {gap}"]


def test_deleted_attachment_is_reported_once(tmp_path: Path) -> None:
    _with_attachment(tmp_path, 4, b"%PDF")
    manifest.write(manifest.build(tmp_path, "DEMO", tool_version="1.0.3"), tmp_path)
    (tmp_path / "attachments" / "1" / "att7_a.pdf").unlink()
    assert manifest.validate(tmp_path)[1] == ["missing file: attachments/1/att7_a.pdf"]


def test_gaps_are_summed_up_by_kind() -> None:
    assert manifest.sum_up_gaps({
        manifest.attachment_gap("att7", "1"), manifest.attachment_gap("att8", "1"),
        "/api/v2/pages/1/attachments", "/api/v2/pages/1/footer-comments",
        "/api/v2/pages/2/footer-comments", "/api/v2/blogposts/3/footer-comments",
        "/api/v2/pages/2/inline-comments", "/api/v2/pages/1/versions",
        "/rest/api/content/1/restriction/byOperation", "space permissions", "space labels",
    }) == [
        "2 attachment(s)",
        "attachments of 1 page(s) or blog post(s)",
        "comments of 3 page(s) or blog post(s)",
        "inline comments of 1 page(s) or blog post(s)",
        "restrictions of 1 page(s) or blog post(s)",
        "versions of 1 page(s) or blog post(s)",
        "space labels",
        "space permissions",
    ]
    assert manifest.sum_up_gaps([]) == []


def test_verify_native_zip_rejects_non_zip(tmp_path):
    f = tmp_path / "x.zip"
    f.write_text("<html>401</html>", encoding="utf-8")
    ok, msg = manifest.verify_native_zip(f)
    assert not ok and "not a ZIP" in msg


def test_verify_native_zip_warns_on_missing_markers(tmp_path):
    f = tmp_path / "x.zip"
    with zipfile.ZipFile(f, "w") as zf:
        zf.writestr("random.txt", "data")
    ok, msg = manifest.verify_native_zip(f)
    assert ok and msg.startswith("WARNING:")


def test_verify_native_zip_accepts_real_export(tmp_path):
    f = tmp_path / "x.zip"
    with zipfile.ZipFile(f, "w") as zf:
        zf.writestr("entities.xml", "<x/>")
        zf.writestr("exportDescriptor.properties", "k=v")
    ok, msg = manifest.verify_native_zip(f)
    assert ok and "valid native export" in msg
