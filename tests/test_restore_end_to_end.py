# Restore against a fake Confluence: back up a space, restore it, look at what arrived.
#
# "Second run" means the user started the same command again: only the files that
# the first run left in the backup folder carry over.
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import requests

from confluence_tool.api_client import ConfluenceClient
from confluence_tool.config import ConfluenceConfig
from confluence_tool.restore import RESTORED_FILES
from confluence_tool.utils import save_json
from tests.fake_confluence import ME, ConfluenceError, FakeConfluence
from tests.old_backups import as_made_by_1_0_2


def link(content_id: str) -> str:
    """A link that refers to a page by its id."""
    return f'<ac:link><ri:page ri:content-id="{content_id}" /></ac:link>'


def text(content: dict) -> str:
    """Return a restored body without the attribution paragraph."""
    return content["body"].split("</em></p>", 1)[1]


def parent_title(wiki: FakeConfluence, page: dict) -> str:
    return wiki.content[page["parentId"]]["title"]


def who(content: dict, operation: str) -> tuple[set[str], set[str]]:
    """Return the account ids and group ids that a restriction names."""
    entry = content["restrictions"][operation]
    return {u["accountId"] for u in entry["user"]}, {g["id"] for g in entry["group"]}


# ----------------------------------------------------------------------
# The normal path
# ----------------------------------------------------------------------

def test_round_trip(wiki: FakeConfluence, backup: Callable, restore: Callable) -> None:
    home = wiki.space("SRC")["homepageId"]
    guide = wiki.add_page("SRC", "Guide", f"<p>Start</p>{link(home)}", parent=home)
    child = wiki.add_page("SRC", "Chapter", "<p>One</p>", parent=guide)
    news = wiki.add_page("SRC", "News", "<p>Hi</p>", kind="blogposts")
    wiki.add_comment(guide, "<p>Nice</p>")
    wiki.add_comment(news, "<p>Congrats</p>")
    wiki.add_attachment(child, "a b.png", b"\x00\x01binary\r\n--")
    wiki.content[guide]["labels"].append({"prefix": "global", "name": "howto"})
    wiki.content[guide]["properties"].append({"key": "status", "value": {"done": True}})
    wiki.space("SRC")["properties"].append({"key": "owner", "value": "Ann"})

    assert restore(backup()) is True

    new_home = wiki.content[wiki.space("DST")["homepageId"]]
    new_guide = wiki.titled("DST", "Guide")
    new_child = wiki.titled("DST", "Chapter")
    new_news = wiki.titled("DST", "News", "blogposts")
    assert len(wiki.in_space("DST")) == 3
    assert (new_home["title"], text(new_home)) == ("Source Home", "<p>Welcome</p>")
    assert text(new_guide) == f"<p>Start</p>{link(new_home['id'])}"
    assert "Originally created by Ann Source on 2026-01-02" in new_guide["body"]
    assert parent_title(wiki, new_guide) == "Source Home"
    assert parent_title(wiki, new_child) == "Guide"
    assert text(new_news) == "<p>Hi</p>"
    [comment] = new_guide["footer-comments"]
    assert comment["text"].endswith("<p>Nice</p>")
    assert len(new_news["footer-comments"]) == 1
    [att] = new_child["attachments"]
    assert (att["title"], wiki.files[att["id"]]) == ("a b.png", b"\x00\x01binary\r\n--")
    assert new_guide["labels"] == [{"prefix": "global", "name": "howto"}]
    assert {"key": "status", "value": {"done": True}} in new_guide["properties"]
    assert wiki.space("DST")["properties"] == [{"key": "owner", "value": "Ann"}]


def test_second_run_of_a_finished_restore_changes_nothing(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    page = wiki.add_page("SRC", "One", "<p>1</p>")
    wiki.add_comment(page, "<p>Hi</p>")
    wiki.add_attachment(page, "a.txt", b"a")
    wiki.content[page]["labels"].append({"prefix": "global", "name": "x"})
    folder = backup()
    restore(folder)
    before = json.dumps(wiki.content, sort_keys=True)
    assert restore(folder) is True
    assert json.dumps(wiki.content, sort_keys=True) == before


def test_existing_space_is_left_alone(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    wiki.add_space("DST")
    wiki.add_page("SRC", "One", "<p>1</p>")
    folder = backup()
    assert restore(folder) is False
    assert len(wiki.in_space("DST")) == 1
    assert restore(folder, overwrite=True) is True
    assert wiki.titled("DST", "One")


# ----------------------------------------------------------------------
# A second run has to finish what the first one could not
# ----------------------------------------------------------------------

@pytest.fixture
def busy(wiki: FakeConfluence) -> FakeConfluence:
    """A space in which everything hangs on the page "Two"."""
    home = wiki.space("SRC")["homepageId"]
    two = wiki.add_page("SRC", "Two", "<p>2</p>", parent=home)
    wiki.add_page("SRC", "One", f"<p>See {link(two)}</p>", parent=home)
    wiki.add_page("SRC", "Below two", "<p>3</p>", parent=two)
    wiki.content[two]["body"] = f"<p>Up: {link(home)}</p>"
    wiki.add_comment(two, "<p>A comment</p>")
    wiki.add_attachment(two, "two.txt", b"2")
    wiki.content[two]["labels"].append({"prefix": "global", "name": "two"})
    wiki.content[two]["properties"].append({"key": "status", "value": 2})
    wiki.content[two]["restrictions"] = {
        "read": {"user": [{"accountId": ME}], "group": []},
    }
    return wiki


@pytest.fixture
def index(wiki: FakeConfluence) -> FakeConfluence:
    """A space with a page "Index" that links to the pages A and B by their ids."""
    home = wiki.space("SRC")["homepageId"]
    a = wiki.add_page("SRC", "A", "<p>a</p>", parent=home)
    b = wiki.add_page("SRC", "B", "<p>b</p>", parent=home)
    wiki.add_page("SRC", "Index", f"<p>{link(a)} {link(b)}</p>", parent=home)
    return wiki


def test_dry_run_writes_nothing(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    files = sorted(Path(folder).rglob("*"))
    busy.calls.clear()
    assert restore(folder, dry_run=True) is True
    assert {method for method, _ in busy.calls} == {"GET"}
    assert busy.space("DST") is None
    assert sorted(Path(folder).rglob("*")) == files


def test_dry_run_adopts_the_homepage_like_the_live_run(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="confluence_tool")
    assert restore(backup(), dry_run=True) is True
    assert "would adopt space homepage as 'Source Home'" in caplog.text
    assert "would create page 'Source Home'" not in caplog.text


def test_dry_run_of_an_unfinished_restore_shows_only_the_rest(
    busy: FakeConfluence, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="confluence_tool")
    folder = backup()
    args = ("--restore", folder, "--target-key", "DST")
    busy.fail("POST", "/pages$", contains='"Two"', status=403)
    assert run_cli(*args) == 1
    files = {p: p.read_bytes() for p in Path(folder).rglob("*") if p.is_file()}
    busy.calls.clear()
    caplog.clear()

    assert run_cli(*args, "--dry-run") == 0
    plan = [line.removeprefix("[DRY] would ") for line in caplog.messages if "[DRY]" in line]
    assert [line for line in plan if line.startswith(("create", "adopt", "apply"))] == [
        "create page 'Two'", "apply restrictions to page 'Two'", "create page 'Below two'",
        "create footer comment on page DRY-1003",
    ]
    assert {method for method, _ in busy.calls} == {"GET"}
    assert {p: p.read_bytes() for p in Path(folder).rglob("*") if p.is_file()} == files


def assert_two_is_complete(wiki: FakeConfluence) -> None:
    two = wiki.titled("DST", "Two")
    home = wiki.space("DST")["homepageId"]
    assert text(two) == f"<p>Up: {link(home)}</p>"
    assert text(wiki.titled("DST", "One")) == f"<p>See {link(two['id'])}</p>"
    assert parent_title(wiki, wiki.titled("DST", "Below two")) == "Two"
    assert len(two["footer-comments"]) == 1
    assert [a["title"] for a in two["attachments"]] == ["two.txt"]
    assert two["labels"] == [{"prefix": "global", "name": "two"}]
    assert {"key": "status", "value": 2} in two["properties"]
    assert who(two, "read") == ({ME}, set())


def test_second_run_fills_in_a_page_that_failed_at_first(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    busy.fail("POST", "/pages$", contains='"Two"', status=403)
    assert restore(folder) is False
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_gaps_left_by_version_1_0_2_are_filled(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """1.0.2 called the later phases complete although a page was missing."""
    folder = backup()
    busy.fail("POST", "/pages$", contains='"Two"', status=403)
    restore(folder)
    progress = Path(folder, "restore_progress.json")
    progress.write_text(json.dumps({
        "completed_phases": [
            "space", "blogposts", "remap", "attachments", "comments",
            "labels", "properties", "restrictions",
        ],
        "items": {},
    }))
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_restore_that_1_0_2_did_without_any_page_is_finished(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """It could not read pages.json, restored the blog posts and called that complete."""
    busy.add_page("SRC", "News", "<p>New</p>", kind="blogposts")
    folder = backup()
    for method in ("PUT", "POST"):
        busy.fail(method, "/pages", status=403, times=9999)
    assert restore(folder) is False
    busy.failures.clear()
    Path(folder, "restore_progress.json").write_text('{"completed_phases": ["space", "pages"]}')
    assert list(json.loads(Path(folder, "id_maps.json").read_text())) == ["blogposts"]
    assert restore(folder) is True
    assert_two_is_complete(busy)
    assert len(busy.in_space("DST", "blogposts")) == 1


@pytest.mark.parametrize("edited", [False, True])
def test_links_that_1_0_2_left_broken_are_corrected(
    index: FakeConfluence, backup: Callable, restore: Callable, edited: bool,
) -> None:
    """It ticked a body off although a link in it led to a page that was missing."""
    folder = backup()
    index.fail("POST", "/pages$", contains='"B"', status=403)
    assert restore(folder) is False
    page = index.titled("DST", "Index")
    if edited:
        index.edit(page, "<p>Added by Ann</p>")
    Path(folder, "restore_progress.json").write_text(json.dumps({
        "completed_phases": ["space", "blogposts", "remap"],
        "items": {"remap": [f"pages:{p['id']}" for p in index.in_space("SRC")]},
    }))
    assert restore(folder) is True
    links = " ".join(link(index.titled("DST", title)["id"]) for title in "AB")
    assert text(page) == f"<p>{links}</p>" + "<p>Added by Ann</p>" * edited
    version = page["version"]["number"]
    assert restore(folder) is True
    assert page["version"]["number"] == version


@pytest.mark.parametrize(("method", "path", "contains"), [
    ("PUT", r"/pages/\d+$", "homepage"),
    ("PUT", r"/pages/\d+$", "ID remap"),
    ("PUT", "/child/attachment$", ""),
    ("POST", "/footer-comments$", ""),
    ("POST", "/label$", ""),
    ("PUT", "/restriction$", ""),
])
def test_any_failed_step_is_reported_and_repeated(
    busy: FakeConfluence, backup: Callable, restore: Callable, method: str, path: str,
    contains: str,
) -> None:
    folder = backup()
    busy.fail(method, path, contains=contains, status=500, times=3)
    assert restore(folder) is False
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_failed_property_is_repeated(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    busy.fail("POST", "/properties$", contains='"status"', status=500, times=3)
    assert restore(folder) is False
    assert restore(folder) is True
    assert_two_is_complete(busy)


@pytest.mark.parametrize("status", [400, 403])
def test_property_that_confluence_refuses_is_no_failure(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    status: int,
) -> None:
    """System properties can't be written; that is not worth a red exit code."""
    caplog.set_level(logging.INFO, logger="confluence_tool")
    folder = backup()
    busy.fail("POST", "/properties$", contains='"status"', status=status)
    assert restore(folder) is True
    assert "1 propert" in caplog.text


@pytest.mark.parametrize("status", [404, 413])
def test_property_that_fails_for_another_reason_is_missing(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    status: int,
) -> None:
    folder = backup()
    busy.fail("POST", "/properties$", contains='"status"', status=status)
    assert restore(folder) is False
    assert "  1 properties\n" in caplog.text
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_expired_login_is_not_a_refused_property(
    busy: FakeConfluence, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """Properties come last, so a session that runs out shows up here first."""
    folder = backup()
    fault = busy.fail("POST", "/properties$", contains='"status"', status=401, times=99)
    args = ("--restore", folder, "--target-key", "DST")
    assert run_cli(*args) == 1
    assert "login" in caplog.text
    assert "Restore complete" not in caplog.text
    fault.times = 0
    assert run_cli(*args) == 0
    assert_two_is_complete(busy)


def test_property_whose_answer_got_lost_is_there_already(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="confluence_tool")
    folder = backup()
    busy.fail("POST", "/properties$", contains='"status"', drop=True, after=True)
    assert restore(folder) is True
    assert "refused" not in caplog.text
    assert_two_is_complete(busy)


def test_edits_made_after_the_restore_survive_a_second_run(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    busy.fail("POST", "/pages$", contains='"Two"', status=403)
    restore(folder)
    one = busy.titled("DST", "One")
    one["body"] += "<p>Added by Ann</p>"
    one["version"] = {"number": one["version"]["number"] + 1, "message": "", "authorId": "acc-ann"}
    restore(folder)
    new_two = busy.titled("DST", "Two")["id"]
    assert text(one) == f"<p>See {link(new_two)}</p><p>Added by Ann</p>"


def test_edit_survives_every_later_run(
    index: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """The third run took the text for its own and put the backup's in its place."""
    old_b = index.titled("SRC", "B")["id"]
    folder = backup()
    index.fail("POST", "/pages$", contains='"A"', status=403)
    index.fail("POST", "/pages$", contains='"B"', status=403, times=2)
    assert restore(folder) is False
    page = index.titled("DST", "Index")
    index.edit(page, "<p>Added by Ann</p>")

    assert restore(folder) is False  # creates A
    new_a = index.titled("DST", "A")["id"]
    assert text(page) == f"<p>{link(new_a)} {link(old_b)}</p><p>Added by Ann</p>"

    assert restore(folder) is True  # creates B
    new_b = index.titled("DST", "B")["id"]
    assert text(page) == f"<p>{link(new_a)} {link(new_b)}</p><p>Added by Ann</p>"


@pytest.mark.parametrize("edited", [False, True])
def test_page_gets_no_new_version_without_a_new_link(
    index: FakeConfluence, backup: Callable, restore: Callable, edited: bool,
) -> None:
    folder = backup()
    never = index.fail("POST", "/pages$", contains='"B"', status=403, times=99)
    assert restore(folder) is False
    page = index.titled("DST", "Index")
    if edited:
        index.edit(page, "<p>Added by Ann</p>")
    # Confluence adds ids to what it is sent, so the text is never quite the same.
    page["body"] = page["body"].replace("<ac:link>", '<ac:link ac:local-id="7f3a">')
    before = json.dumps(page)
    assert restore(folder) is False
    assert restore(folder) is False
    assert json.dumps(page) == before
    never.times = 0
    assert restore(folder) is True
    assert f'ri:content-id="{index.titled("DST", "B")["id"]}"' in page["body"]
    assert ("Added by Ann" in page["body"]) is edited


def test_link_update_whose_answer_got_lost_is_not_sent_again(
    index: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    index.fail("PUT", r"/pages/\d+$", contains="ID remap", drop=True, after=True)
    assert restore(folder) is False
    page = index.titled("DST", "Index")
    before = json.dumps(page)
    assert restore(folder) is True
    assert json.dumps(page) == before


def test_new_title_survives_a_later_run(
    index: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    index.fail("POST", "/pages$", contains='"B"', status=403)
    assert restore(folder) is False
    page = index.titled("DST", "Index")
    page["title"] = "Contents"
    index.edit(page, "")
    assert restore(folder) is True
    assert page["title"] == "Contents"
    assert link(index.titled("DST", "B")["id"]) in page["body"]


@pytest.fixture
def private_home(busy: FakeConfluence) -> FakeConfluence:
    """The same space with a homepage that only the API user may read."""
    home = busy.content[busy.space("SRC")["homepageId"]]
    home["restrictions"] = {"read": {"user": [{"accountId": ME}], "group": []}}
    return busy


@pytest.mark.parametrize("times", [1, 3])
@pytest.mark.parametrize("fault", [{"drop": True}, {"status": 504}], ids=["lost", "504"])
def test_homepage_whose_answer_got_lost_is_recognised(
    private_home: FakeConfluence, backup: Callable, restore: Callable, fault: dict[str, Any],
    times: int,
) -> None:
    """The retry is refused, because the version exists; every page below it was left out."""
    folder = backup()
    private_home.fail(
        "PUT", r"/pages/\d+$", contains="homepage", after=True, times=times, **fault)
    assert restore(folder) is True
    home = private_home.content[private_home.space("DST")["homepageId"]]
    assert (text(home), home["version"]["number"]) == ("<p>Welcome</p>", 2)
    assert who(home, "read") == ({ME}, set())
    assert_two_is_complete(private_home)


@pytest.mark.parametrize("lookup", [{"status": 500}, {"drop": True}, {"status": 403}])
def test_private_homepage_is_named_if_it_may_be_open(
    private_home: FakeConfluence, backup: Callable, restore: Callable,
    caplog: pytest.LogCaptureFixture, lookup: dict[str, Any],
) -> None:
    folder = backup()
    private_home.fail(
        "PUT", r"/pages/\d+$", contains="homepage", drop=True, after=True, times=3)
    private_home.fail("GET", "/versions$", times=3, **lookup)
    assert restore(folder) is False
    home = private_home.content[private_home.space("DST")["homepageId"]]
    assert (text(home), home["restrictions"]) == ("<p>Welcome</p>", {})
    assert "'Source Home' WAS RESTRICTED" in caplog.text
    private_home.failures.clear()
    assert restore(folder) is True
    assert who(home, "read") == ({ME}, set())


@pytest.mark.parametrize("fault", [{"status": 403}, {"status": 409}])
def test_homepage_that_was_refused_raises_no_alarm(
    private_home: FakeConfluence, backup: Callable, restore: Callable,
    caplog: pytest.LogCaptureFixture, fault: dict[str, Any],
) -> None:
    folder = backup()
    # An earlier restore of this backup has left its version in the space.
    assert restore(folder) is True
    start_over(folder)
    private_home.fail("PUT", r"/pages/\d+$", contains="homepage", **fault)
    assert restore(folder, overwrite=True) is False
    assert "Failed to adopt homepage" in caplog.text
    assert "WAS RESTRICTED" not in caplog.text


def test_edited_homepage_is_not_restored_again(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """Its first restore had worked, but the answer got lost with the connection."""
    folder = backup()
    busy.fail("PUT", r"/pages/\d+$", contains="homepage", drop=True, after=True, times=3)
    busy.fail("GET", "/versions$", drop=True, times=3)
    assert restore(folder) is False
    home = busy.content[busy.space("DST")["homepageId"]]
    busy.edit(home, "<p>Added by Ann</p>")
    assert restore(folder) is True
    assert text(home) == "<p>Welcome</p><p>Added by Ann</p>"
    assert_two_is_complete(busy)


def test_homepage_of_an_older_restore_is_not_taken_for_this_one(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """DST was the target of another backup before; its homepage has to be replaced."""
    home = busy.content[busy.add_space("DST")["homepageId"]]
    home["version"] = {"number": 7, "message": "restore: adopt homepage", "authorId": ME,
                       "createdAt": "2026-01-05T10:00:00.000Z"}
    folder = backup()
    busy.fail("PUT", r"/pages/\d+$", contains="homepage", status=500, times=3)
    assert restore(folder, overwrite=True) is False
    assert restore(folder) is True
    assert (home["title"], text(home)) == ("Source Home", "<p>Welcome</p>")


@pytest.mark.parametrize("times", [1, 3])
@pytest.mark.parametrize("fault", [
    {"drop": True}, {"status": 504}, {"status": 524}, {"status": 200, "body": b"<html>"},
], ids=["lost", "504", "524", "web page"])
def test_page_whose_answer_got_lost_is_found_again(
    busy: FakeConfluence, backup: Callable, restore: Callable, fault: dict[str, Any], times: int,
) -> None:
    """The retry is refused because the title exists: the page is there."""
    folder = backup()
    busy.fail("POST", "/pages$", contains='"Two"', after=True, times=times, **fault)
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_half_an_emoji_does_not_stop_the_restore(
    wiki: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """A program that cuts a text can leave one; no file name and no URL can hold it."""
    page = wiki.add_page("SRC", "a\ud83d", "<p>b\ud83d</p>")
    wiki.add_attachment(page, "c\ud83d.txt", b"c")
    wiki.add_comment(page, "<p>d\ud83d</p>")
    wiki.add_page("SRC", "e\ud83d")
    folder = backup()
    wiki.fail("POST", "/pages$", contains='"e', status=500, times=3)
    assert restore(folder) is False  # it looks for the page by its title
    assert "Failed to create page 'e" in caplog.text
    assert restore(folder) is True
    new = wiki.titled("DST", "a\ud83d")
    assert text(new) == "<p>b\ud83d</p>"
    assert [a["title"] for a in new["attachments"]] == ["c_.txt"]
    assert new["footer-comments"][0]["text"].endswith("<p>d\ud83d</p>")


def adf(words: str) -> str:
    """A body in Atlassian Document Format; it gets no attribution note."""
    paragraph = {"type": "paragraph", "content": [{"type": "text", "text": words}]}
    return json.dumps({"type": "doc", "version": 1, "content": [paragraph]})


@pytest.mark.parametrize("path", ["/pages$", "/rest/api/space$"])
def test_first_attempt_counts_although_the_last_one_was_turned_away(
    busy: FakeConfluence, backup: Callable, restore: Callable, path: str,
) -> None:
    """An error after the work was done, and then the rate limit: it is there all the same."""
    folder = backup()
    contains = '"Two"' if path == "/pages$" else ""
    busy.fail("POST", path, contains=contains, status=500, after=True)
    busy.fail("POST", path, contains=contains, status=429, times=2)
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_claim_on_the_space_outlives_the_rate_limit(
    busy: FakeConfluence, backup: Callable, restore: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The space turns up later than the restore looks for it."""
    folder = backup()
    create, late = busy._create_space, []

    def slow(body: dict) -> dict:
        late.append(body)
        raise ConfluenceError(504, "Gateway Timeout")

    monkeypatch.setattr(busy, "_create_space", slow)
    busy.fail("POST", "/rest/api/space$", status=504, after=True)
    busy.fail("POST", "/rest/api/space$", status=429, times=2)
    assert restore(folder) is False
    monkeypatch.setattr(busy, "_create_space", create)
    create(late[0])
    assert restore(folder) is True
    assert_two_is_complete(busy)


@pytest.fixture
def adf_wiki(wiki: FakeConfluence, config: ConfluenceConfig) -> FakeConfluence:
    """A space for a backup with BODY_FORMAT=atlas_doc_format."""
    config.body_format = "atlas_doc_format"
    home = wiki.space("SRC")["homepageId"]
    wiki.content[home]["body"] = adf("Welcome")
    two = wiki.add_page("SRC", "Two", adf("2"), parent=home)
    wiki.add_page("SRC", "Below two", adf("3"), parent=two)
    return wiki


def test_adf_page_whose_answer_got_lost_is_found_again(
    adf_wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    adf_wiki.fail("POST", "/pages$", contains='"Two"', drop=True, after=True)
    # Confluence adds ids to the elements of a text that it is sent.
    add_page = adf_wiki.add_page

    def with_ids(key: str, title: str, body: str = "", *args: Any, **extra: Any) -> str:
        body = body.replace('"type": "paragraph"', '"type": "paragraph", "attrs": {"localId": "x"}')
        return add_page(key, title, body, *args, **extra)

    adf_wiki.add_page = with_ids
    assert restore(folder) is True
    assert parent_title(adf_wiki, adf_wiki.titled("DST", "Below two")) == "Two"


def test_pages_come_back_in_the_order_of_the_page_tree(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """The API lists them by id, and Confluence puts a new page below the ones it has."""
    home = wiki.space("SRC")["homepageId"]
    three = wiki.add_page("SRC", "3", parent=home, position=900)
    wiki.add_page("SRC", "1", parent=home, position=20)
    wiki.add_page("SRC", "2", parent=home, position=100)
    wiki.add_page("SRC", "3.2", parent=three, position=8)
    wiki.add_page("SRC", "3.1", parent=three, position=7)
    assert restore(backup()) is True
    assert [p["title"] for p in wiki.in_space("DST")][1:] == ["1", "2", "3", "3.1", "3.2"]


def test_blog_posts_come_back_oldest_first(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """They all get the date of the restore, so only the order can still tell their age."""
    for title, year in (("New", 2026), ("Old", 2024), ("Newer", 2025)):
        wiki.add_page("SRC", title, kind="blogposts", createdAt=f"{year}-01-02T10:00:00.000Z")
    assert restore(backup()) is True
    assert [p["title"] for p in wiki.in_space("DST", "blogposts")] == ["Old", "Newer", "New"]


@pytest.mark.parametrize("body_format", ["storage", "atlas_doc_format"])
def test_two_blog_posts_with_one_title_are_never_taken_for_the_same(
    wiki: FakeConfluence, backup: Callable, restore: Callable, config: ConfluenceConfig,
    body_format: str,
) -> None:
    """Confluence refuses the second title; its comments must not land on the first post."""
    config.body_format = body_format
    body = "<p>Nothing new</p>" if body_format == "storage" else adf("Nothing new")
    for _ in range(2):
        post = wiki.add_page("SRC", "Weekly update", body, kind="blogposts")
        wiki.add_comment(post, body)
    folder = backup()
    wiki.fail("POST", "/properties$", contains="original_provenance", status=500, times=99)
    assert restore(folder) is False
    assert restore(folder) is False
    [post] = wiki.in_space("DST", "blogposts")
    assert len(post["footer-comments"]) == 1


def test_blog_post_of_an_interrupted_run_is_found_on_another_day(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """Confluence takes the title again the next day. The first copy stayed, open to all."""
    restricted(wiki, read=(["acc-ann"], []), kind="blogposts")
    folder = backup()
    wiki.fail("POST", "/blogposts$", drop=True, after=True, times=3)
    wiki.fail("GET", "/api/v2/blogposts$", drop=True, times=3)
    assert restore(folder) is False
    wiki.titled("DST", "Secret", "blogposts")["createdAt"] = "2026-01-02T10:00:00.000Z"
    assert restore(folder) is True
    post = wiki.titled("DST", "Secret", "blogposts")
    assert who(post, "read") == ({"acc-ann", ME}, set())


@pytest.mark.parametrize("difference", [
    {}, {"authorId": "acc-ann"}, {"createdAt": "2026-01-02T10:00:00.000Z"}, {"body": adf("Mine")},
    {"version": {"number": 2, "message": "", "authorId": ME}},
    {"properties": [{"key": "original_provenance", "value": {}}]},
], ids=["none", "author", "older than the backup", "text", "edited", "restored before"])
def test_adf_page_that_may_be_somebody_elses_is_never_taken_over(
    adf_wiki: FakeConfluence, backup: Callable, restore: Callable, difference: dict[str, Any],
) -> None:
    folder = backup()
    adf_wiki.add_space("DST")
    theirs = adf_wiki.add_page("DST", "Two", **{
        "body": adf("2"), "authorId": ME, "createdAt": "2099-01-01T00:00:00.000Z",
    } | difference)
    before = json.dumps(adf_wiki.content[theirs])
    lost_copy = difference == {}  # only without any difference it can be the restore's own
    assert restore(folder, overwrite=True) is lost_copy
    assert (json.dumps(adf_wiki.content[theirs]) != before) is lost_copy


def test_page_of_somebody_else_is_never_taken_over(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    busy.add_space("DST")
    theirs = busy.add_page("DST", "Two", "<p>Not from the backup</p>")
    assert restore(folder, overwrite=True) is False
    assert busy.content[theirs]["body"] == "<p>Not from the backup</p>"
    assert busy.content[theirs]["footer-comments"] == []


def test_page_of_an_earlier_restore_is_not_taken_for_a_lost_one(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """Without its state files, a restore must not add every comment again."""
    folder = backup()
    restore(folder)
    for name in ("id_maps.json", "restore_progress.json"):
        Path(folder, name).unlink()
    assert restore(folder, overwrite=True) is False
    assert len(busy.titled("DST", "Two")["footer-comments"]) == 1


def test_restore_into_the_source_space_brings_nothing_back(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """README, Restore Safety: a title that exists is refused, with all pages below it."""
    folder = backup()
    del busy.content[busy.titled("SRC", "Below two")["id"]]
    pages = {p["title"]: json.dumps(p) for p in busy.in_space("SRC")}
    assert restore(folder, "SRC", overwrite=True) is False
    after = {p["title"]: json.dumps(p) for p in busy.in_space("SRC")}
    assert set(after) == set(pages)
    assert [title for title in pages if after[title] != pages[title]] == ["Source Home"]


def test_lost_connection_ends_cleanly_and_can_be_resumed(
    busy: FakeConfluence, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    folder = backup()
    busy.fail("POST", "/footer-comments$", drop=True, times=3)
    args = ("--restore", folder, "--target-key", "DST")
    assert run_cli(*args) == 1
    assert "onnection" in caplog.text
    assert run_cli(*args) == 0
    assert_two_is_complete(busy)


@pytest.mark.parametrize("title", ["tab\there.txt", "What?.txt", "Звіт " * 50 + ".docx"])
def test_file_keeps_its_name_even_if_no_disk_could_store_it(
    wiki: FakeConfluence, backup: Callable, restore: Callable, title: str,
) -> None:
    wiki.add_attachment(wiki.add_page("SRC", "One"), title, b"data")
    assert restore(backup()) is True
    [att] = wiki.titled("DST", "One")["attachments"]
    assert (att["title"], wiki.files[att["id"]]) == (title, b"data")


def test_file_that_an_older_version_saved_under_another_name_is_found(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    wiki.add_attachment(wiki.add_page("SRC", "One"), "tab\there.txt", b"data")
    folder = backup()
    [file] = [path for path in Path(folder, "attachments").rglob("*") if path.is_file()]
    # 1.0.2 kept the tab. Windows can't store it, so any other name has to do there.
    old_name = file.name.replace("_here", "-here" if os.name == "nt" else "\there")
    file.rename(file.with_name(old_name))
    assert restore(folder) is True
    [att] = wiki.titled("DST", "One")["attachments"]
    assert (att["title"], wiki.files[att["id"]]) == ("tab\there.txt", b"data")


def test_file_that_breaks_the_connection_does_not_block_the_rest(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    busy.fail("PUT", "/child/attachment$", drop=True, times=3)
    assert restore(folder) is False
    two = busy.titled("DST", "Two")
    assert (len(two["footer-comments"]), two["attachments"]) == (1, [])


def test_restore_stops_soon_if_the_line_is_dead(
    wiki: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """With the default settings every lost request takes half a minute."""
    page = wiki.add_page("SRC", "One")
    for n in range(30):
        wiki.add_attachment(page, f"{n}.txt", b"a")
    folder = backup()
    wiki.fail("PUT", "/child/attachment$", drop=True, times=9999)
    wiki.fail("GET", "/user/current$", drop=True, times=9999)
    wiki.calls.clear()
    assert restore(folder) is False
    assert len([c for c in wiki.calls if c[0] == "PUT" and c[1].endswith("/attachment")]) == 3
    assert "Connection to Confluence lost" in caplog.text


@pytest.mark.parametrize(("method", "path"), [
    ("POST", "/rest/api/space$"), ("PUT", r"/pages/\d+$"), ("POST", "/pages$"),
    ("PUT", "/restriction$"), ("PUT", "/child/attachment$"), ("POST", "/footer-comments$"),
    ("POST", "/label$"), ("POST", r"/pages/\d+/properties$"), ("POST", r"/spaces/\d+/properties$"),
])
def test_sign_in_page_of_a_proxy_is_no_success(
    busy: FakeConfluence, backup: Callable, restore: Callable, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, method: str, path: str,
) -> None:
    """It answers everything with status 200. All that was sent to it passed for restored."""
    busy.space("SRC")["properties"].append({"key": "owner", "value": "Ann"})
    folder = backup()
    handle = busy.handle

    def signed_out(request: Any, raw: bytes) -> None:
        if request.command == method and re.search(path, request.path):
            for verb in ("GET", "POST", "PUT"):
                busy.fail(verb, ".", status=200, body=b"<html>Please sign in</html>", times=9999)
        handle(request, raw)

    monkeypatch.setattr(busy, "handle", signed_out)
    assert restore(folder) is False
    assert "Restore complete" not in caplog.text
    monkeypatch.setattr(busy, "handle", handle)
    busy.failures.clear()
    assert restore(folder) is True
    assert_two_is_complete(busy)
    assert busy.space("DST")["properties"] == [{"key": "owner", "value": "Ann"}]


def test_file_that_can_not_be_read_does_not_block_the_rest(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    folder = backup()
    [file] = [path for path in Path(folder, "attachments").rglob("*") if path.is_file()]
    file.unlink()
    file.mkdir()  # stands for a file without read permission
    assert restore(folder) is False
    assert "  1 attachments\n" in caplog.text
    assert len(busy.titled("DST", "Two")["footer-comments"]) == 1


# ----------------------------------------------------------------------
# A file in the backup folder that is not what the backup has saved
# ----------------------------------------------------------------------

@pytest.mark.parametrize(("damage", "problem"), [
    (lambda file: file.write_bytes(b"01234"), "5 bytes instead of 10"),
    (lambda file: file.write_bytes(b"x" * 10), "SHA-256"),
    (lambda file: file.write_bytes(b""), "0 bytes instead of 10"),
    (lambda file: file.unlink(), "missing"),
], ids=["cut", "changed", "emptied", "gone"])
def test_damaged_file_is_named_and_not_uploaded(
    busy: FakeConfluence, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
    damage: Callable, problem: str,
) -> None:
    """Half a file went to Confluence, and the restore called itself complete."""
    busy.add_attachment(busy.titled("SRC", "Two")["id"], "report.pdf", b"0123456789")
    folder = backup()
    [file] = Path(folder, "attachments").rglob("*_report.pdf")
    damage(file)
    args = ("--restore", folder, "--target-key", "DST")
    for options, summary in ((["--dry-run"], "A restore would leave out:"),
                             ([], "Restore finished, but not restored:")):
        caplog.clear()
        assert run_cli(*args, *options) == 1
        [warning] = [m for m in caplog.messages if "report.pdf" in m]
        assert "'Two'" in warning and problem in warning
        assert f"attachments/{file.parent.name}/{file.name}" in warning  # where it belongs
        assert summary in caplog.messages and "  1 attachments\n" in caplog.text
        assert "Restore complete" not in caplog.text
    assert_two_is_complete(busy)  # with two.txt, but without report.pdf
    file.write_bytes(b"0123456789")
    assert run_cli(*args) == 0
    files = {a["title"]: busy.files[a["id"]] for a in busy.titled("DST", "Two")["attachments"]}
    assert files == {"two.txt": b"2", "report.pdf": b"0123456789"}


def test_intact_file_is_found_next_to_a_damaged_one(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """Both have the id in their name, and so has the folder of an unpacked archive."""
    busy.add_attachment(busy.titled("SRC", "Two")["id"], "report.pdf", b"0123456789")
    folder = backup()
    [file] = Path(folder, "attachments").rglob("*_report.pdf")
    att_id = file.name.split("_")[0]
    file.with_name(f"{att_id}_a damaged copy.pdf").write_bytes(b"01234")
    file.with_name(f"{att_id}_an unpacked folder").mkdir()
    assert restore(folder) is True
    files = {a["title"]: busy.files[a["id"]] for a in busy.titled("DST", "Two")["attachments"]}
    assert files == {"two.txt": b"2", "report.pdf": b"0123456789"}


def test_file_that_was_added_to_the_backup_by_hand_closes_the_gap(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """It was uploaded, but every run still said that the backup lacks it."""
    two = busy.titled("SRC", "Two")["id"]
    lost = busy.add_attachment(two, "lost.pdf", b"0123456789")
    busy.fail("GET", f"/{lost}/download$", status=403, times=99)
    folder = backup()
    Path(folder, "attachments", two, f"{lost}_lost.pdf").write_bytes(b"0123456789")
    for dry_run in (True, False, False):  # the last run finds everything done
        caplog.clear()
        assert restore(folder, dry_run=dry_run) is True
        assert "The backup itself" not in caplog.text
    assert "lost.pdf" in [a["title"] for a in busy.titled("DST", "Two")["attachments"]]


def test_file_that_can_not_be_compared_does_not_block_the_rest(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(_: Path) -> str:
        raise PermissionError(13, "Permission denied")

    folder = backup()
    with monkeypatch.context() as patch:
        patch.setattr("confluence_tool.manifest.sha256_file", refuse)
        assert restore(folder) is False
    assert "Permission denied" in caplog.text and "  1 attachments\n" in caplog.text
    assert len(busy.titled("DST", "Two")["footer-comments"]) == 1
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_file_under_another_name_is_compared_all_the_same(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """Another disk may take the name only in another form. The id in front of it stays."""
    folder = backup()
    [file] = Path(folder, "attachments").rglob("*_two.txt")
    file = file.rename(file.with_name(file.name.replace("two", "TWO_")))
    file.write_bytes(b"3")
    assert restore(folder) is False
    file.write_bytes(b"2")
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_file_that_1_0_2_left_out_of_the_manifest_is_uploaded(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """It took a *.log for a log of its own, so there is nothing to compare the file with."""
    wiki.add_attachment(wiki.add_page("SRC", "One"), "catalina.log", b"ERROR")
    folder = backup()
    as_made_by_1_0_2(folder)
    assert restore(folder) is True
    [att] = wiki.titled("DST", "One")["attachments"]
    assert (att["title"], wiki.files[att["id"]]) == ("catalina.log", b"ERROR")


# ----------------------------------------------------------------------
# Confluence takes the same comment twice, so the restore has to be careful
# ----------------------------------------------------------------------

@pytest.mark.parametrize("times", [1, 99])
@pytest.mark.parametrize("fault", [
    {"drop": True}, {"cut": 3}, {"status": 500}, {"status": 504}, {"status": 200, "body": b""},
], ids=["lost", "cut off", "500", "504", "empty"])
def test_comment_whose_answer_got_lost_is_not_posted_twice(
    busy: FakeConfluence, backup: Callable, restore: Callable, fault: dict[str, Any], times: int,
) -> None:
    folder = backup()
    busy.fail("POST", "/footer-comments$", after=True, times=times, **fault)
    assert restore(folder) is True
    assert_two_is_complete(busy)


@pytest.mark.parametrize("fault", [
    {"drop": True}, {"status": 500}, {"status": 429}, {"status": 200, "body": b"<html>"},
], ids=["lost", "500", "429", "web page"])
def test_comment_that_did_not_arrive_is_posted_again(
    busy: FakeConfluence, backup: Callable, restore: Callable, fault: dict[str, Any],
) -> None:
    folder = backup()
    busy.fail("POST", "/footer-comments$", times=2, **fault)
    assert restore(folder) is True
    assert_two_is_complete(busy)


@pytest.mark.parametrize("arrived", [True, False])
def test_comment_is_sent_once_if_the_answer_takes_too_long(
    busy: FakeConfluence, backup: Callable, restore: Callable, client: ConfluenceClient,
    monkeypatch: pytest.MonkeyPatch, arrived: bool,
) -> None:
    folder = backup()
    request, sent = client.session.request, []

    def timing_out(method: str, url: str, **options: Any) -> requests.Response:
        if method == "POST" and url.endswith("/footer-comments"):
            sent.append(url)
            if arrived:
                request(method, url, **options)
            raise requests.ReadTimeout("no answer within 30 s")
        return request(method, url, **options)

    with monkeypatch.context() as patch:
        patch.setattr(client.session, "request", timing_out)
        assert restore(folder) is arrived
    assert len(sent) == 1
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_comment_that_confluence_may_still_work_on_is_left_for_the_next_run(
    busy: FakeConfluence, backup: Callable, restore: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a timeout the comment can still turn up, minutes later."""
    folder = backup()
    route, late = busy._route, []

    def slow(method: str, path: str, query: dict, raw: bytes, request: Any) -> tuple[int, Any]:
        if (method, path) == ("POST", "/api/v2/footer-comments"):
            late.append(json.loads(raw))
            raise ConfluenceError(504, "Gateway Timeout")
        return route(method, path, query, raw, request)

    monkeypatch.setattr(busy, "_route", slow)
    assert restore(folder) is False
    [comment] = late  # sent once only
    busy.add_comment(comment["pageId"], comment["body"]["value"], author=ME)
    monkeypatch.setattr(busy, "_route", route)
    assert restore(folder) is True
    assert_two_is_complete(busy)


def forget_comments(folder: str) -> None:
    """Leave the state of a run that was killed before it could record its comments."""
    path = Path(folder, "restore_progress.json")
    state = json.loads(path.read_text(encoding="utf-8"))
    del state["items"]["comments"]
    path.write_text(json.dumps(state), encoding="utf-8")


def test_comment_is_recognised_although_confluence_has_changed_it(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """It adds ids of its own; the date in the attribution note stays."""
    folder = backup()
    assert restore(folder) is True
    [comment] = busy.titled("DST", "Two")["footer-comments"]
    comment["text"] = comment["text"].replace("<p>", '<p local-id="7f3a">').replace(
        "A comment", "<ac:task-uuid>0b1c</ac:task-uuid>A&nbsp;comment")
    forget_comments(folder)
    assert restore(folder) is True
    assert_two_is_complete(busy)


@pytest.mark.parametrize("body_format", ["storage", "atlas_doc_format"])
@pytest.mark.parametrize("deleted", [0, 1, 3])
def test_comments_with_the_same_words_are_told_apart(
    wiki: FakeConfluence, backup: Callable, restore: Callable, config: ConfluenceConfig,
    body_format: str, deleted: int,
) -> None:
    """Three times "+1 for <b>", two of them at the same moment."""
    config.body_format = body_format
    body = "<p>+1 for &lt;b&gt;</p>" if body_format == "storage" else adf("+1 for <b>")
    page = wiki.add_page("SRC", "One", body)
    for day in ("03", "03", "04"):
        wiki.add_comment(page, body, f"2026-01-{day}T10:00:00.000Z")
    folder = backup()
    wiki.fail("POST", "/footer-comments$", drop=True, after=True)
    assert restore(folder) is True
    comments = wiki.titled("DST", "One")["footer-comments"]
    assert len(comments) == 3
    del comments[:deleted]
    forget_comments(folder)
    assert restore(folder) is True
    assert len(wiki.titled("DST", "One")["footer-comments"]) == 3


def test_comment_that_the_backup_holds_twice_is_posted_once(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """Confluence can list a page twice, and then the backup reads its comments twice."""
    folder = backup()
    for name in ("pages.json", "comments/footer.json"):
        path = Path(folder, name)
        path.write_text(json.dumps(json.loads(path.read_text(encoding="utf-8")) * 2))
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_page_that_is_found_again_gets_no_comment_twice(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """Without its state files and without the property that tells it from a lost page."""
    folder = backup()
    busy.fail("POST", "/properties$", contains="original_provenance", status=500, times=99)
    assert restore(folder) is False
    for name in ("id_maps.json", "restore_progress.json"):
        Path(folder, name).unlink()
    restore(folder, overwrite=True)
    assert len(busy.titled("DST", "Two")["footer-comments"]) == 1


def test_comments_that_can_not_be_looked_up_are_not_posted(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    folder = backup()
    assert restore(folder) is True
    forget_comments(folder)
    busy.fail("GET", "/footer-comments$", status=500, times=3)
    assert restore(folder) is False
    assert "  1 comments\n" in caplog.text
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_comment_waits_for_the_page_it_links_to(
    wiki: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """It kept the old id for good if the page could only be created by a later run."""
    target = wiki.add_page("SRC", "Target", "<p>t</p>")
    talk = wiki.add_page("SRC", "Talk", "<p>talk</p>")
    wiki.add_comment(talk, f"<p>See {link(target)}</p>")
    wiki.add_comment(talk, "<p>Fine</p>", "2026-01-04T08:00:00.000Z")
    folder = backup()
    wiki.fail("POST", "/pages$", contains='"Target"', status=403)
    assert restore(folder) is False
    assert "  1 comments\n" in caplog.text
    assert restore(folder) is True
    [fine, see] = wiki.titled("DST", "Talk")["footer-comments"]
    assert fine["text"].endswith("<p>Fine</p>")
    assert see["text"].endswith(f"<p>See {link(wiki.titled('DST', 'Target')['id'])}</p>")


# ----------------------------------------------------------------------
# The first steps: the space, its homepage and the state file
# ----------------------------------------------------------------------

@pytest.mark.parametrize("times", [1, 3])
@pytest.mark.parametrize("fault", [{"drop": True}, {"status": 504}], ids=["lost", "504"])
def test_space_whose_answer_got_lost_is_used(
    busy: FakeConfluence, backup: Callable, restore: Callable, fault: dict[str, Any], times: int,
) -> None:
    folder = backup()
    busy.fail("POST", "/rest/api/space$", after=True, times=times, **fault)
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_space_whose_answer_got_lost_is_used_by_the_next_run(
    busy: FakeConfluence, backup: Callable, restore: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The line dies while Confluence creates the space, and nobody can look."""
    folder = backup()
    create = busy._create_space

    def create_and_vanish(body: dict) -> dict:
        busy.fail("GET", ".", drop=True, times=99)
        return create(body)

    monkeypatch.setattr(busy, "_create_space", create_and_vanish)
    busy.fail("POST", "/rest/api/space$", drop=True, after=True, times=3)
    assert restore(folder) is False
    assert busy.space("DST")
    busy.failures.clear()
    assert restore(folder) is True
    assert_two_is_complete(busy)


@pytest.mark.parametrize(("fault", "name"), [
    ({"drop": True, "times": 3}, "Team space"),  # the request never arrived
    ({"status": 403}, "Source"),                 # it was refused
])
def test_space_that_somebody_else_has_created_since_is_left_alone(
    busy: FakeConfluence, backup: Callable, restore: Callable, fault: dict[str, Any], name: str,
) -> None:
    folder = backup()
    busy.fail("POST", "/rest/api/space$", **fault)
    assert restore(folder) is False
    assert busy.space("DST") is None
    busy.add_space("DST", name)
    assert restore(folder) is False
    assert [p["title"] for p in busy.in_space("DST")] == [f"{name} Home"]
    assert restore(folder, overwrite=True) is True


def test_key_of_a_trashed_space_is_explained(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    folder = backup()
    busy.fail("POST", "/rest/api/space$", status=400, body={"message": "The key already exists"})
    assert restore(folder) is False
    assert "Trashed Spaces" in caplog.text


@pytest.mark.parametrize("fault", [{"status": 500}, {"drop": True}, {"status": 200, "body": b""}])
def test_failed_homepage_lookup_leaves_no_second_homepage(
    busy: FakeConfluence, backup: Callable, restore: Callable, fault: dict[str, Any],
) -> None:
    folder = backup()
    busy.fail("GET", r"/api/v2/spaces/\d+$", times=3, **fault)
    assert restore(folder, target_name="Docs (restored)") is False
    assert [p["title"] for p in busy.in_space("DST")] == ["Docs (restored) Home"]
    assert restore(folder, target_name="Docs (restored)") is True
    assert busy.content[busy.space("DST")["homepageId"]]["title"] == "Source Home"
    assert len(busy.in_space("DST")) == 4
    assert_two_is_complete(busy)


@pytest.mark.parametrize("exists", [False, True])
def test_folder_that_can_not_be_written_stops_the_restore_before_it_starts(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch, exists: bool,
) -> None:
    def read_only(*_: object) -> None:
        raise PermissionError(13, "Permission denied")

    folder = backup()
    if exists:
        busy.add_space("DST")
    busy.calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr("confluence_tool.progress.save_json", read_only)
        assert restore(folder, overwrite=exists) is False
    assert "not writable" in caplog.text
    assert {method for method, _ in busy.calls} == {"GET"}
    assert restore(folder, overwrite=exists) is True


@pytest.mark.parametrize("writes", [1, 2, 3, 5, 8, 12])
def test_disk_that_is_full_halfway_through(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch, writes: int,
) -> None:
    room = [writes]

    def filling_up(data: Any, path: str) -> None:
        room[0] -= 1
        if room[0] < 0:
            raise OSError(28, "No space left on device")
        save_json(data, path)

    folder = backup()
    with monkeypatch.context() as patch:
        patch.setattr("confluence_tool.progress.save_json", filling_up)
        assert restore(folder) is False
    assert "No space left on device" in caplog.text
    for page in busy.in_space("DST"):
        assert page["title"] != "Two" or page["restrictions"]  # private, whatever happened
    assert restore(folder) is True
    assert_two_is_complete(busy)


# ----------------------------------------------------------------------
# The saved state belongs to one space
# ----------------------------------------------------------------------

@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]], ids=["live", "dry-run"])
@pytest.mark.parametrize("old_state", [False, True])
@pytest.mark.parametrize("exists", [False, True])
def test_state_of_another_restore_is_refused(
    busy: FakeConfluence, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
    exists: bool, old_state: bool, dry_run: list[str],
) -> None:
    folder = backup()
    assert run_cli("--restore", folder, "--target-key", "TEST") == 0
    if old_state:  # up to 1.0.2 the state did not say which space it is for
        Path(folder, "restore_progress.json").write_text('{"completed_phases": ["space"]}')
    if exists:
        busy.add_space("DST")
    caplog.clear()
    assert run_cli("--restore", folder, "--target-key", "DST", *dry_run) == 1
    assert "id_maps.json" in caplog.text
    assert len(busy.in_space("DST")) == 1 if exists else busy.space("DST") is None


@pytest.mark.parametrize("old_state", [False, True])
def test_recreated_space_is_another_space(
    busy: FakeConfluence, backup: Callable, restore: Callable, old_state: bool,
) -> None:
    folder = backup()
    restore(folder)
    if old_state:
        Path(folder, "restore_progress.json").write_text('{"completed_phases": ["space"]}')
    for page in busy.in_space("DST"):
        del busy.content[page["id"]]
    del busy.spaces[busy.space("DST")["id"]]
    assert restore(folder) is False
    for name in ("id_maps.json", "restore_progress.json"):
        Path(folder, name).unlink()
    assert restore(folder) is True
    assert_two_is_complete(busy)


def test_interrupted_restore_goes_on_without_overwrite(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    busy.fail("PUT", r"/pages/\d+$", drop=True, times=3)  # right after the space was created
    assert restore(folder) is False
    assert restore(folder) is True
    assert_two_is_complete(busy)


@pytest.mark.parametrize("name", ["id_maps.json", "restore_progress.json", "pages.json"])
def test_damaged_file_stops_the_restore(
    busy: FakeConfluence, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
    name: str,
) -> None:
    folder = backup()
    Path(folder, name).write_text('{"pages": {"1"')
    assert run_cli("--restore", folder, "--target-key", "DST") == 1
    assert name in caplog.text
    assert busy.space("DST") is None


@pytest.mark.parametrize("name", RESTORED_FILES)
def test_file_that_got_lost_stops_the_restore(
    busy: FakeConfluence, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
    name: str,
) -> None:
    """Without restrictions.json the private pages came back open, and nobody was told."""
    folder = backup()
    Path(folder, name).unlink()
    args = ("--restore", folder, "--target-key", "DST")
    assert run_cli(*args) == 1
    assert name in caplog.text
    assert busy.space("DST") is None
    if name != "pages.json":  # everything else needs the pages
        Path(folder, name).write_text("[]")  # the user wants to do without it
        assert run_cli(*args) == 0


def test_parts_that_were_not_backed_up_do_not_stop_the_restore(
    busy: FakeConfluence, backup: Callable, restore: Callable, config: ConfluenceConfig,
) -> None:
    config.include_attachments = config.include_comments = config.include_blogposts = False
    config.include_restrictions = False
    assert restore(backup()) is True
    assert busy.titled("DST", "Two")["footer-comments"] == []


def test_failed_space_lookup_does_not_count_as_a_free_key(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    busy.fail("GET", "/api/v2/spaces$", status=503, times=3)
    busy.calls.clear()
    assert restore(folder) is False
    assert not [call for call in busy.calls if call[0] == "POST"]


# ----------------------------------------------------------------------
# A backup with gaps: everything else comes back, but that is not all
# ----------------------------------------------------------------------

@pytest.mark.parametrize(("path", "lacks"), [
    (r"/pages/\d+/footer-comments$", "comments of 4 page(s) or blog post(s)"),
    (r"/pages/\d+/inline-comments$", "inline comments of 4 page(s) or blog post(s)"),
    (r"/pages/\d+/labels$", "labels of 4 page(s) or blog post(s)"),
    (r"/pages/\d+/properties$", "properties of 4 page(s) or blog post(s)"),
    (r"/pages/\d+/attachments$", "attachments of 4 page(s) or blog post(s)"),
    ("/restriction/byOperation$", "restrictions of 4 page(s) or blog post(s)"),
    ("/download$", "1 attachment(s)"),
    (r"/spaces/\d+/permissions$", "space permissions"),
    (r"/spaces/\d+/labels$", "space labels"),
    (r"/spaces/\d+/properties$", "space properties"),
])
def test_gap_in_the_backup_is_in_the_last_lines(
    busy: FakeConfluence, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
    path: str, lacks: str,
) -> None:
    """The restore ended with "Restore complete." and exit code 0, whatever the backup lacked."""
    busy.fail("GET", path, status=403, times=99)
    folder = backup()
    busy.failures.clear()
    caplog.set_level(logging.INFO, logger="confluence_tool")
    for options in (["--dry-run"], [], []):  # no later run can do better
        caplog.clear()
        assert run_cli("--restore", folder, "--target-key", "DST", *options) == 1
        head, what, advice = caplog.messages[-3:]
        assert head.startswith("The backup itself lacks")
        assert what == f"  {lacks}"
        assert "Another run" in advice and "new backup" in advice
        assert "complete" not in caplog.text
        assert "not restored:" not in caplog.text and "leave out" not in caplog.text
    assert len(busy.in_space("DST")) == 4


def test_file_that_the_backup_lacks_is_counted_once(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """Its page is missing at first as well. That is a failure, which a later run repairs."""
    lost = busy.add_attachment(busy.titled("SRC", "Two")["id"], "lost.pdf", b"1")
    busy.fail("GET", f"/{lost}/download$", status=403, times=99)
    folder = backup()
    caplog.clear()
    busy.fail("POST", "/pages$", contains='"Two"', status=403)
    assert restore(folder) is False
    assert "  1 attachments\n" in caplog.text  # two.txt, which has to wait for the page
    assert "  1 attachment(s)\n" in caplog.text
    caplog.clear()
    assert restore(folder) is False
    assert [m for m in caplog.messages if "'lost.pdf'" in m and "'Two'" in m]
    assert "not restored:" not in caplog.text
    assert "  1 attachment(s)\n" in caplog.text
    assert_two_is_complete(busy)


# ----------------------------------------------------------------------
# What was private stays private
# ----------------------------------------------------------------------

def restricted(
    wiki: FakeConfluence, read: tuple = ((), ()), update: tuple = ((), ()), kind: str = "pages",
) -> None:
    """Add "Secret" to SRC, limited to (users, groups) per operation."""
    page = wiki.add_page("SRC", "Secret", "<p>Salaries</p>", kind=kind)
    wiki.content[page]["restrictions"] = {
        operation: {
            "user": [{"type": "known", "accountId": u} for u in users],
            "group": [{"type": "group", "id": g, "name": wiki.groups.get(g, g)} for g in groups],
        }
        for operation, (users, groups) in (("read", read), ("update", update))
        if users or groups
    }


@pytest.mark.parametrize("kind", ["pages", "blogposts"])
@pytest.mark.parametrize("later", [False, True], ids=["same run", "next run"])
def test_private_page_gets_the_note_about_its_author(
    wiki: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    kind: str, later: bool,
) -> None:
    """Without a word it was missing if it could not be set at first."""
    restricted(wiki, read=([ME], []), kind=kind)
    folder = backup()
    if later:
        wiki.fail("POST", f"/{kind}/.*/properties$", contains="original_provenance", status=500, times=99)
        assert restore(folder) is False
        assert "properties\n" in caplog.text
        wiki.failures.clear()
    assert restore(folder) is True
    [note] = wiki.titled("DST", "Secret", kind)["properties"]
    assert note["key"] == "original_provenance" and note["value"]["authorId"]


def test_note_about_the_author_replaces_none_from_an_earlier_restore(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """The source was restored itself, so it has such a property, and the key is unique."""
    page = wiki.add_page("SRC", "One", "<p>1</p>")
    wiki.content[page]["properties"].append({"key": "original_provenance", "value": {"sourceId": "7"}})
    assert restore(backup()) is True
    [note] = wiki.titled("DST", "One")["properties"]
    assert note["value"]["sourceId"] == page


def _private_page(wiki: FakeConfluence, lists: dict[str, Any], kind: str) -> str:
    """Add "Secret" with something of everything on it, and return its id."""
    restricted(wiki, **lists, kind=kind)
    page = wiki.titled("SRC", "Secret", kind)
    other = wiki.add_page("SRC", "Other", "<p>x</p>")
    page["body"] = f"<p>Salaries</p>{link(other)}"
    page["labels"].append({"prefix": "global", "name": "hr"})
    page["properties"].append({"key": "status", "value": 1})
    wiki.add_attachment(page["id"], "list.csv", b"a;b")
    wiki.add_comment(page["id"], "<p>Hi</p>")
    return page["id"]


@pytest.mark.parametrize("kind", ["pages", "blogposts"])
@pytest.mark.parametrize("lists", [
    {"read": ([ME], [])}, {"read": (["acc-ann"], ["g-1"])}, {"update": (["acc-ann"], [])},
    {"read": (["acc-ann", ME], []), "update": ([ME], [])},
], ids=["only me", "others", "editing", "both"])
def test_private_page_comes_back_with_everything_on_it(
    wiki: FakeConfluence, backup: Callable, restore: Callable, kind: str, lists: dict[str, Any],
) -> None:
    """On a real site its files and labels were refused: the API user was only a viewer."""
    wiki.groups.setdefault("g-1", "staff")
    _private_page(wiki, lists, kind)
    assert restore(backup()) is True
    page = wiki.titled("DST", "Secret", kind)
    assert [a["title"] for a in page["attachments"]] == ["list.csv"]
    assert [label["name"] for label in page["labels"]] == ["hr"]
    assert {p["key"] for p in page["properties"]} == {"status", "original_provenance"}
    assert len(page["footer-comments"]) == 1
    assert link(wiki.titled("DST", "Other")["id"]) in page["body"]
    # In the end it has the lists of the source, and no list where the source has none.
    assert set(page["restrictions"]) == set(lists)
    for operation, (users, groups) in lists.items():
        assert who(page, operation) == ({*users, ME}, set(groups))


def _without_its_file(wiki: FakeConfluence, backup: Callable, restore: Callable) -> tuple:
    """Restore a page that only Ann may view, but not its file. Returns folder and page."""
    _private_page(wiki, {"read": (["acc-ann"], [])}, "pages")
    folder = backup()
    wiki.fail("PUT", "/child/attachment$", status=500, times=99)
    assert restore(folder) is False
    wiki.failures.clear()
    return folder, wiki.titled("DST", "Secret")


def test_private_page_has_its_own_lists_after_a_run_that_is_not_complete(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """A file that can never be restored must not leave the API user as the only editor."""
    folder, page = _without_its_file(wiki, backup, restore)
    assert set(page["restrictions"]) == {"read"}
    assert who(page, "read") == ({"acc-ann", ME}, set())
    # The API user is only a viewer by now, and the next run can add the file all the same.
    assert restore(folder) is True
    assert [a["title"] for a in page["attachments"]] == ["list.csv"]
    assert set(page["restrictions"]) == {"read"}


@pytest.mark.parametrize(("path", "what"), [
    ("/properties$", "{page}"), (r"/pages/\d+$", "Salaries"), ("/child/attachment$", ""),
    ("/footer-comments$", ""), ("/label$", ""), ("/properties$", '"status"'),
], ids=["just created", "links", "files", "comments", "labels", "properties"])
def test_private_page_has_its_own_lists_after_an_interrupted_restore_was_finished(
    wiki: FakeConfluence, backup: Callable, restore: Callable, path: str, what: str,
) -> None:
    page_id = _private_page(wiki, {"read": (["acc-ann"], [])}, "pages")
    folder = backup()
    for method in ("POST", "PUT"):
        wiki.fail(method, path, contains=what.replace("{page}", page_id), drop=True, times=9999)
    assert restore(folder) is False
    wiki.failures.clear()
    page = wiki.titled("DST", "Secret")
    assert who(page, "read") == ({"acc-ann", ME}, set())
    before = json.dumps(wiki.content[page["id"]])
    assert restore(folder, dry_run=True) is True
    assert json.dumps(wiki.content[page["id"]]) == before
    assert restore(folder) is True
    assert set(page["restrictions"]) == {"read"}
    assert ([a["title"] for a in page["attachments"]], len(page["labels"])) == (["list.csv"], 1)


@pytest.mark.parametrize(("editors", "complete"), [(["acc-ann"], False), (["acc-ann", ME], True)])
def test_list_of_editors_that_people_have_set_is_left_alone(
    wiki: FakeConfluence, backup: Callable, restore: Callable, editors: list[str], complete: bool,
) -> None:
    folder, page = _without_its_file(wiki, backup, restore)
    page["restrictions"]["update"] = {"user": [{"accountId": u} for u in editors], "group": []}
    assert restore(folder) is complete
    assert who(page, "update") == (set(editors), set())
    assert len(page["attachments"]) == complete


def test_viewer_who_was_taken_off_the_list_stays_off(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder, page = _without_its_file(wiki, backup, restore)
    page["restrictions"]["read"] = {"user": [{"accountId": ME}], "group": []}
    assert restore(folder) is True
    assert who(page, "read") == ({ME}, set())


@pytest.mark.parametrize("answer", [
    {"status": 500, "times": 3}, {"status": 200, "body": b"<html>Please sign in</html>"},
], ids=["500", "web page"])
def test_limit_on_editing_that_can_not_be_lifted_is_reported(
    wiki: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    answer: dict[str, Any],
) -> None:
    _private_page(wiki, {"read": (["acc-ann"], [])}, "pages")
    folder = backup()
    wiki.fail("PUT", "/restriction$", contains='{"user": [], "group": []}', **answer)
    assert restore(folder) is False
    page = wiki.titled("DST", "Secret")
    assert who(page, "update") == ({ME}, set())
    assert "Only you can edit 'Secret'" in caplog.text and "  1 restrictions\n" in caplog.text
    assert restore(folder) is True
    assert set(page["restrictions"]) == {"read"}


def test_restriction_that_leaves_out_the_api_user(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """Confluence refuses it, and the page used to stay open to everyone."""
    restricted(wiki, read=(["acc-ann"], []))
    assert restore(backup()) is True
    assert who(wiki.titled("DST", "Secret"), "read") == ({"acc-ann", ME}, set())


def test_restricted_blog_post(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    restricted(wiki, read=(["acc-ann"], []), kind="blogposts")
    assert restore(backup()) is True
    assert who(wiki.titled("DST", "Secret", "blogposts"), "read") == ({"acc-ann", ME}, set())


def test_group_is_found_by_name_on_another_site(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    wiki.groups = {"g-old": "hr", "g-x": "hr-interns"}
    restricted(wiki, read=([], ["g-old"]))
    folder = backup()
    wiki.groups = {"g-x": "hr-interns", "g-new": "hr"}
    assert restore(folder) is True
    assert who(wiki.titled("DST", "Secret"), "read") == ({ME}, {"g-new"})


def test_unknown_people_and_groups_do_not_open_the_page(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    wiki.users["acc-gone"] = "Gone"
    wiki.groups = {"g-gone": "old team"}
    restricted(wiki, read=(["acc-ann", "acc-gone"], ["g-gone"]), update=(["acc-gone"], []))
    folder = backup()
    del wiki.users["acc-gone"]
    wiki.groups = {}
    restore(folder)
    page = wiki.titled("DST", "Secret")
    assert who(page, "read") == ({"acc-ann", ME}, set())
    assert who(page, "update") == ({ME}, set())


def test_editor_who_was_not_listed_as_a_viewer(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    wiki.groups = {"g": "hr"}
    restricted(wiki, read=([], ["g"]), update=(["acc-ann"], []))
    assert restore(backup()) is True
    page = wiki.titled("DST", "Secret")
    assert who(page, "read") == ({"acc-ann", ME}, {"g"})
    assert who(page, "update") == ({"acc-ann", ME}, set())


@pytest.mark.parametrize("kind", ["pages", "blogposts"])
def test_refused_restriction_leaves_the_page_closed(
    wiki: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    restricted(wiki, read=(["acc-ann"], []), kind=kind)
    folder = backup()
    wiki.fail("PUT", "/restriction$", contains="acc-ann", status=400, times=1)
    assert restore(folder) is False
    assert who(wiki.titled("DST", "Secret", kind), "read") == ({ME}, set())
    assert "Secret" in caplog.text
    assert restore(folder) is True
    assert who(wiki.titled("DST", "Secret", kind), "read") == ({"acc-ann", ME}, set())


def test_private_page_is_limited_before_the_next_one_is_created(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """A big space takes hours; private pages must not stay open that long."""
    folder = backup()
    busy.calls.clear()
    restore(folder)
    steps = [
        (method, path.rsplit("/", 1)[1]) for method, path in busy.calls
        if path.endswith("/restriction") or (method, path) == ("POST", "/api/v2/pages")
    ]
    assert steps[:3] == [("POST", "pages"), ("PUT", "restriction"), ("POST", "pages")]


@pytest.mark.parametrize(("status", "body"), [(500, None), (200, {"type": "anonymous"})])
def test_nothing_is_created_if_private_pages_could_not_be_limited(
    busy: FakeConfluence, backup: Callable, restore: Callable, status: int, body: dict | None,
) -> None:
    folder = backup()
    busy.fail("GET", "/user/current$", status=status, body=body, times=3)
    assert restore(folder) is False
    assert busy.space("DST") is None


def test_open_page_is_named_if_the_connection_breaks_at_the_wrong_moment(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    folder = backup()
    busy.fail("PUT", "/restriction$", drop=True, times=99)
    assert restore(folder) is False
    assert "'Two' WAS RESTRICTED AND IS NOW OPEN" in caplog.text


@pytest.mark.parametrize("lookup", [{"status": 500}, {"drop": True}])
@pytest.mark.parametrize(("creation", "times"), [
    ({"drop": True}, 1), ({"drop": True}, 3), ({"status": 504}, 3),
])
def test_private_page_is_named_if_it_may_exist_without_its_restrictions(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    creation: dict[str, Any], times: int, lookup: dict[str, Any],
) -> None:
    """Confluence has created it, but the restore can neither know nor find out."""
    folder = backup()
    busy.fail("POST", "/pages$", contains='"Two"', after=True, times=times, **creation)
    busy.fail("GET", "/api/v2/pages$", times=3, **lookup)
    assert restore(folder) is False
    assert not busy.titled("DST", "Two")["restrictions"]
    assert "'Two' WAS RESTRICTED" in caplog.text
    assert restore(folder) is True
    assert_two_is_complete(busy)


@pytest.mark.parametrize("body", [b"", b"<html>Please sign in</html>"], ids=["empty", "web page"])
@pytest.mark.parametrize("is_set", [False, True])
def test_restriction_counts_only_if_it_is_there(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    is_set: bool, body: bytes,
) -> None:
    """The page of a proxy has status 200, too. "Two" passed for private, for good."""
    folder = backup()
    busy.fail("PUT", "/restriction$", status=200, body=body, after=is_set, times=2)
    assert restore(folder) is is_set
    assert bool(busy.titled("DST", "Two")["restrictions"]) is is_set
    assert ("'Two' WAS RESTRICTED AND IS NOW OPEN" in caplog.text) is not is_set
    assert restore(folder) is True
    assert_two_is_complete(busy)


@pytest.mark.parametrize(("read", "reader"), [((["acc-ann"], []), "acc-ann"), (([], ["g"]), '"g"')])
def test_page_that_is_limited_to_the_api_user_is_not_finished(
    wiki: FakeConfluence, backup: Callable, restore: Callable, read: tuple, reader: str,
) -> None:
    """An empty answer proves nothing, although the page is closed already."""
    wiki.groups = {"g": "hr"}
    restricted(wiki, read=read)
    folder = backup()
    wiki.fail("PUT", "/restriction$", contains=reader, status=400)
    assert restore(folder) is False
    wiki.fail("PUT", "/restriction$", contains=reader, status=200, body=b"")
    assert restore(folder) is False
    assert who(wiki.titled("DST", "Secret"), "read") == ({ME}, set())
    assert restore(folder) is True
    assert who(wiki.titled("DST", "Secret"), "read") == ({*read[0], ME}, {*read[1]})


@pytest.mark.parametrize("kind", ["pages", "blogposts"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_page_that_may_have_been_private_is_named(
    wiki: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    kind: str, dry_run: bool,
) -> None:
    """The backup could not read its restrictions, so the restore can't set them."""
    restricted(wiki, read=(["acc-ann"], []), kind=kind)
    secret = wiki.titled("SRC", "Secret", kind)["id"]
    wiki.fail("GET", f"/{secret}/restriction/byOperation$", status=403)
    folder = backup()
    caplog.clear()
    assert restore(folder, dry_run=dry_run) is False
    assert [m for m in caplog.messages if "may view" in m and "'Secret'" in m]
    assert "'Source Home'" not in caplog.text


@pytest.mark.parametrize("old", [True, False])
def test_backup_without_the_restrictions_of_blog_posts_says_so(
    wiki: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
    old: bool,
) -> None:
    """Versions before 1.0.3 did not save them."""
    wiki.add_page("SRC", "News", "<p>Hi</p>", kind="blogposts")
    folder = backup()
    if old:
        as_made_by_1_0_2(folder)
    assert restore(folder) is True
    assert ("may view a blog post" in caplog.text) is old


@pytest.fixture
def bobs(wiki: FakeConfluence) -> FakeConfluence:
    """A page that Bob wrote and that only Bob may read."""
    wiki.users["acc-bob"] = "Bob Builder"
    restricted(wiki, read=(["acc-bob"], []))
    wiki.titled("SRC", "Secret")["authorId"] = "acc-bob"
    return wiki


def start_over(folder: str) -> None:
    """Do what README, Restore Safety, says before a restore into a second space."""
    for name in ("id_maps.json", "restore_progress.json"):
        Path(folder, name).unlink()


def test_user_who_was_unknown_at_the_rehearsal_is_looked_up_again(
    bobs: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    del bobs.users["acc-bob"]  # the test site has no Bob
    assert restore(folder, "TEST") is True
    start_over(folder)
    bobs.users["acc-bob"] = "Bob Builder"
    assert restore(folder, "DST") is True
    page = bobs.titled("DST", "Secret")
    assert who(page, "read") == ({"acc-bob", ME}, set())
    assert "Originally created by Bob Builder" in page["body"]


def test_user_who_was_known_at_the_rehearsal_only_is_left_out(
    bobs: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """Confluence refused the list on every run, so the restore could never finish."""
    folder = backup()
    assert restore(folder, "TEST") is True
    start_over(folder)
    del bobs.users["acc-bob"]
    assert restore(folder, "DST") is True
    assert who(bobs.titled("DST", "Secret"), "read") == ({ME}, set())
    assert "left out of 'read': acc-bob" in caplog.text


def test_user_cache_of_an_earlier_version_is_not_used(
    bobs: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    old = Path(folder, "user_cache.json")
    old.write_text('{"acc-bob": null, "acc-ann": "Somebody Else"}')
    bobs.fail("GET", r"/api/v2/spaces/\d+$", status=500, times=3)  # stops once the state is saved
    assert restore(folder) is False
    assert restore(folder) is True
    page = bobs.titled("DST", "Secret")
    assert who(page, "read") == ({"acc-bob", ME}, set())
    assert "Originally created by Bob Builder" in page["body"]


# ----------------------------------------------------------------------
# Results, names and formats
# ----------------------------------------------------------------------

def test_exit_code_tells_whether_everything_was_restored(
    busy: FakeConfluence, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="confluence_tool")
    folder = backup()
    busy.fail("POST", "/pages$", contains='"Two"', status=403)
    args = ("--restore", folder, "--target-key", "DST")
    assert run_cli(*args) == 1
    # "Two" and the page below it, and what hangs on "Two"
    for missing in ("2 pages", "1 remap", "1 attachments", "1 comments", "1 labels",
                    "1 properties", "1 restrictions"):
        assert f"  {missing}\n" in caplog.text
    assert "Restore complete" not in caplog.text
    caplog.clear()
    assert run_cli(*args) == 0
    assert "Restore complete" in caplog.text


def test_main_py_passes_the_exit_code_on(tmp_path: Path) -> None:
    root = Path(__file__).parent.parent
    env_file = tmp_path / ".env"
    env_file.write_text(
        "CONFLUENCE_URL=https://x.atlassian.net\nCONFLUENCE_EMAIL=a@b.c\n"
        f"CONFLUENCE_API_TOKEN=t\nBACKUP_ROOT={tmp_path.as_posix()}\n",
    )
    result = subprocess.run(
        [sys.executable, str(root / "main.py"), "--env", str(env_file), "--validate",
         str(tmp_path / "nothing")],
        capture_output=True, check=False, cwd=root,
    )
    assert result.returncode == 1


def test_failed_name_lookup_is_not_remembered(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    wiki.add_page("SRC", "One", "<p>1</p>")
    folder = backup()
    wiki.fail("GET", "/rest/api/user$", status=503, times=3)
    restore(folder)
    assert "Originally created by Ann Source" in wiki.titled("DST", "One")["body"]


def test_failed_name_lookup_remembered_by_version_1_0_2_is_repeated(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    wiki.add_page("SRC", "One", "<p>1</p>")
    folder = backup()
    Path(folder, "user_cache.json").write_text('{"acc-ann": "acc-ann"}')
    restore(folder)
    assert "Originally created by Ann Source" in wiki.titled("DST", "One")["body"]


def test_links_in_comments_follow_the_pages(
    wiki: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    page = wiki.add_page("SRC", "One", "<p>1</p>")
    wiki.add_comment(page, link(page) + '<ri:page ri:space-key="SRC" ri:content-title="One" />')
    restore(backup())
    new = wiki.titled("DST", "One")
    [comment] = new["footer-comments"]
    assert link(new["id"]) in comment["text"]
    assert 'ri:space-key="DST"' in comment["text"]


@pytest.mark.parametrize("rep", ["storage", "atlas_doc_format"])
def test_links_by_address_lead_to_the_restored_pages(
    wiki: FakeConfluence, backup: Callable, restore: Callable, config: ConfluenceConfig, rep: str,
) -> None:
    """A real site showed it: scripts write such links, and ADF has no others."""
    def body(space: str, page_id: str) -> str:
        address = f"{config.site_origin}/wiki/spaces/{space}/pages/{page_id}/One"
        if rep == "storage":
            return f'<p><a href="{address}">see</a></p>'
        return json.dumps({"type": "doc", "content": [{"type": "inlineCard", "attrs": {"url": address}}]})

    config.body_format = rep
    page = wiki.add_page("SRC", "One", body("SRC", "1"))
    other = wiki.add_page("SRC", "Two", body("SRC", page))
    wiki.add_comment(other, body("SRC", page))
    restore(backup())
    new = wiki.titled("DST", "Two")
    expected = body("DST", wiki.titled("DST", "One")["id"])
    assert expected in new["body"]
    assert expected in new["footer-comments"][0]["text"]


def test_bodies_are_restored_in_the_format_they_were_saved_in(
    wiki: FakeConfluence, backup: Callable, restore: Callable, config: ConfluenceConfig,
) -> None:
    """BODY_FORMAT may have changed since; the pages used to come back empty."""
    wiki.add_page("SRC", "One", '{"type":"doc"}')
    config.body_format = "atlas_doc_format"
    folder = backup()
    config.body_format = "storage"
    restore(folder)
    assert wiki.titled("DST", "One")["body"] == '{"type":"doc"}'
