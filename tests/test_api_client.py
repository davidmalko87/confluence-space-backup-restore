# Tests for confluence_tool.api_client: retries, pauses, unusable answers and downloads
import builtins
from pathlib import Path
from typing import Any

import pytest
import requests

from confluence_tool import api_client
from confluence_tool.api_client import ConfluenceApiError, ConfluenceClient
from tests.fake_confluence import FakeConfluence

SPACES = {"keys": "SRC", "limit": 1}


# ----------------------------------------------------------------------
# Retries and pauses (the test config allows 3 attempts)
# ----------------------------------------------------------------------

@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_is_respected(
    wiki: FakeConfluence, client: ConfluenceClient, waits: list[float], status: int,
) -> None:
    wiki.fail("GET", "/spaces$", status=status, headers={"Retry-After": "1847"})
    assert client.get("/api/v2/spaces", SPACES)["results"]
    assert waits == [1847]


@pytest.mark.parametrize("headers", [{}, {"Retry-After": "Fri, 25 Dec 2026 10:00:00 GMT"}])
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_pauses_get_longer_without_a_usable_retry_after(
    wiki: FakeConfluence, client: ConfluenceClient, waits: list[float], status: int,
    headers: dict[str, str],
) -> None:
    wiki.fail("GET", "/spaces$", status=status, times=2, headers=headers)
    assert client.get("/api/v2/spaces", SPACES)["results"]
    assert waits == [2, 4]


@pytest.mark.parametrize("fault", [
    {"status": 503}, {"status": 429, "headers": {"Retry-After": "1847"}}, {"drop": True},
])
def test_nobody_waits_after_the_last_attempt(
    wiki: FakeConfluence, client: ConfluenceClient, waits: list[float], fault: dict[str, Any],
) -> None:
    wiki.fail("GET", "/spaces$", times=99, **fault)
    with pytest.raises((ConfluenceApiError, requests.ConnectionError)):
        client.get("/api/v2/spaces", SPACES)
    assert len(wiki.calls) == 3
    assert len(waits) == 2


def test_error_names_the_last_status(wiki: FakeConfluence, client: ConfluenceClient) -> None:
    wiki.fail("GET", "/spaces$", status=503, body=b"down for maintenance", times=3)
    with pytest.raises(ConfluenceApiError, match="HTTP 503 .* down for maintenance"):
        client.get("/api/v2/spaces", SPACES)


@pytest.mark.parametrize(("path", "params"), [
    ("/api/v2/spaces", {"keys": "SRC", "description-format": "storage"}),
    ("/api/v2/spaces/1001/pages", {"body-format": "storage", "limit": 500}),
    ("/api/v2/spaces/1001/pages", {"body-format": "html"}),
])
def test_fake_refuses_what_confluence_refuses(
    client: ConfluenceClient, path: str, params: dict[str, Any],
) -> None:
    """Otherwise such a request fails on a real site only; the first one did once."""
    with pytest.raises(ConfluenceApiError, match="HTTP 400"):
        client.get(path, params)


def test_answer_that_breaks_off_is_asked_for_again(
    wiki: FakeConfluence, client: ConfluenceClient, waits: list[float],
) -> None:
    wiki.fail("GET", "/spaces$", cut=10)
    assert client.get("/api/v2/spaces", SPACES)["results"]
    assert waits == [2]


# ----------------------------------------------------------------------
# A 2xx answer that holds no JSON object
# ----------------------------------------------------------------------

NO_OBJECT = pytest.mark.parametrize("body", [b"", b"<html>Please sign in</html>", b"[]", b"null"])


@NO_OBJECT
@pytest.mark.parametrize("status", [200, 202, 204])
def test_get_never_takes_an_unusable_answer_for_an_empty_one(
    wiki: FakeConfluence, client: ConfluenceClient, body: bytes, status: int,
) -> None:
    fault = wiki.fail("GET", "/spaces$", status=status, body=b"" if status == 204 else body)
    assert client.get("/api/v2/spaces", SPACES)["results"]  # the next attempt is good
    fault.times = 99
    with pytest.raises(ConfluenceApiError, match=f"HTTP {status}"):
        client.get("/api/v2/spaces", SPACES)


@NO_OBJECT
def test_write_without_an_answer_is_fine(
    wiki: FakeConfluence, client: ConfluenceClient, body: bytes,
) -> None:
    page = wiki.add_page("SRC", "One")
    wiki.fail("POST", "/label$", status=200, body=body, after=True)
    assert client.post(f"/rest/api/content/{page}/label", [{"name": "x"}]) == {}
    assert wiki.content[page]["labels"] == [{"name": "x"}]


@NO_OBJECT
def test_success_that_confluence_did_not_send_is_a_lost_connection(
    wiki: FakeConfluence, client: ConfluenceClient, tmp_path: Path, body: bytes,
) -> None:
    """A proxy that wants a new sign-in answers everything, a write as well, with a 200."""
    page = wiki.add_page("SRC", "One")
    (tmp_path / "a.txt").write_bytes(b"a")
    for method in ("GET", "POST", "PUT"):
        wiki.fail(method, ".", status=200, body=body, times=9999)
    for request in (
        lambda: client.get("/api/v2/spaces", SPACES),
        lambda: client.post(f"/rest/api/content/{page}/label", [{"name": "x"}]),
        lambda: client.put(f"/rest/api/content/{page}/restriction", []),
        lambda: client.upload_file(
            f"/rest/api/content/{page}/child/attachment", str(tmp_path / "a.txt")),
    ):
        wiki.calls.clear()
        with pytest.raises(requests.ConnectionError, match="no answer from Confluence"):
            request()
        assert len(wiki.calls) <= 6


def test_refusal_is_an_answer(wiki: FakeConfluence, client: ConfluenceClient) -> None:
    """An API token need not be allowed to see its own user."""
    wiki.fail("GET", "/user/current$", status=403)
    client.check_connection()


# ----------------------------------------------------------------------
# Downloads
# ----------------------------------------------------------------------

@pytest.fixture
def file(wiki: FakeConfluence) -> str:
    """The download path of a file with 16 bytes."""
    page = wiki.add_page("SRC", "One")
    att_id = wiki.add_attachment(page, "contract.pdf", b"0123456789ABCDEF")
    return f"/rest/api/content/{page}/child/attachment/{att_id}/download"


@pytest.mark.parametrize(("pattern", "fault"), [
    ("/download$", {"drop": True}),
    ("/download$", {"status": 503}),
    ("^/media/", {"drop": True}),
    ("^/media/", {"cut": 5}),
    ("^/media/", {"status": 429}),
    ("^/media/", {"status": 200, "body": b"0123"}),
    ("^/media/", {"status": 200, "body": b"<html>Please sign in</html>"}),
])
def test_download_goes_on_after_a_pause(
    wiki: FakeConfluence, client: ConfluenceClient, waits: list[float], file: str,
    tmp_path: Path, pattern: str, fault: dict[str, Any],
) -> None:
    dest = tmp_path / "files" / "att1_contract.pdf"
    wiki.fail("GET", pattern, times=2, **fault)
    assert client.download_file(file, str(dest), 16) is True
    assert dest.read_bytes() == b"0123456789ABCDEF"
    assert waits == [2, 4]
    assert list(dest.parent.iterdir()) == [dest]


@pytest.mark.parametrize("fault", [
    {"status": 200, "body": b"0123"}, {"status": 503}, {"status": 404}, {"cut": 5}, {"drop": True},
])
def test_failed_download_leaves_no_file(
    wiki: FakeConfluence, client: ConfluenceClient, file: str, tmp_path: Path,
    fault: dict[str, Any],
) -> None:
    wiki.fail("GET", "^/media/", times=99, **fault)
    try:
        assert client.download_file(file, str(tmp_path / "att1_contract.pdf"), 16) is False
    except requests.RequestException:
        assert "status" not in fault
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("status", [401, 403, 404])
def test_refused_download_is_not_repeated(
    wiki: FakeConfluence, client: ConfluenceClient, waits: list[float], file: str,
    tmp_path: Path, status: int,
) -> None:
    wiki.fail("GET", "/download$", status=status, times=99)
    assert client.download_file(file, str(tmp_path / "f"), 16) is False
    assert (len(wiki.calls), waits) == (1, [])


@pytest.mark.parametrize("size", [None, 0])
def test_download_of_unknown_size_is_taken_as_it_is(
    client: ConfluenceClient, file: str, tmp_path: Path, size: int | None,
) -> None:
    assert client.download_file(file, str(tmp_path / "f"), size) is True
    assert (tmp_path / "f").read_bytes() == b"0123456789ABCDEF"


def test_full_disk_leaves_no_half_file(
    client: ConfluenceClient, file: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The restore would upload it under the name of the real file."""
    client.config.chunk_size = 4

    class FullDisk:
        """A file that takes two chunks and no more."""

        def __init__(self, path: str, mode: str) -> None:
            self.file, self.room = builtins.open(path, mode), 2

        def __enter__(self) -> "FullDisk":
            return self

        def __exit__(self, *_: object) -> None:
            self.file.close()

        def write(self, data: bytes) -> int:
            self.room -= 1
            if self.room < 0:
                raise OSError(28, "No space left on device")
            return self.file.write(data)

    monkeypatch.setattr(api_client, "open", FullDisk, raising=False)
    assert client.download_file(file, str(tmp_path / "att1_contract.pdf"), 16) is False
    assert list(tmp_path.iterdir()) == []
    assert "No space left on device" in caplog.text
