# Restore against a fake Confluence: back up a space, restore it, look at what arrived.
#
# "Second run" means the user started the same command again: only the files that
# the first run left in the backup folder carry over.
import json
import logging
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from confluence_tool.config import ConfluenceConfig
from tests.fake_confluence import ME, FakeConfluence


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


def test_property_that_confluence_refuses_is_no_failure(
    busy: FakeConfluence, backup: Callable, restore: Callable, caplog: pytest.LogCaptureFixture,
) -> None:
    """System properties can't be written; that is not worth a red exit code."""
    caplog.set_level(logging.INFO, logger="confluence_tool")
    folder = backup()
    busy.fail("POST", "/properties$", contains='"status"', status=403)
    assert restore(folder) is True
    assert "1 propert" in caplog.text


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


def test_page_whose_answer_got_lost_is_found_again(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    """The retry is refused because the title exists: the page is there."""
    folder = backup()
    busy.fail("POST", "/pages$", contains='"Two"', drop=True, after=True)
    assert restore(folder) is True
    assert_two_is_complete(busy)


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
    file.rename(file.with_name(file.name.replace("_here", "\there")))
    assert restore(folder) is True
    assert wiki.titled("DST", "One")["attachments"]


def test_file_that_breaks_the_connection_does_not_block_the_rest(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    busy.fail("PUT", "/child/attachment$", drop=True, times=3)
    assert restore(folder) is False
    two = busy.titled("DST", "Two")
    assert (len(two["footer-comments"]), two["attachments"]) == (1, [])


# ----------------------------------------------------------------------
# The saved state belongs to one space
# ----------------------------------------------------------------------

@pytest.mark.parametrize("old_state", [False, True])
@pytest.mark.parametrize("exists", [False, True])
def test_state_of_another_restore_is_refused(
    busy: FakeConfluence, backup: Callable, run_cli: Callable, caplog: pytest.LogCaptureFixture,
    exists: bool, old_state: bool,
) -> None:
    folder = backup()
    assert run_cli("--restore", folder, "--target-key", "TEST") == 0
    if old_state:  # up to 1.0.2 the state did not say which space it is for
        Path(folder, "restore_progress.json").write_text('{"completed_phases": ["space"]}')
    if exists:
        busy.add_space("DST")
    caplog.clear()
    assert run_cli("--restore", folder, "--target-key", "DST") == 1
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


def test_failed_space_lookup_does_not_count_as_a_free_key(
    busy: FakeConfluence, backup: Callable, restore: Callable,
) -> None:
    folder = backup()
    busy.fail("GET", "/api/v2/spaces$", status=503, times=3)
    busy.calls.clear()
    assert restore(folder) is False
    assert not [call for call in busy.calls if call[0] == "POST"]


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
