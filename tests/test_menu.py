# Tests for confluence_tool.menu, driven by scripted answers
from collections.abc import Callable
from pathlib import Path

import pytest

from confluence_tool import backup as backup_module
from confluence_tool import menu
from confluence_tool.backup import cleanup_incomplete
from confluence_tool.config import ConfluenceConfig
from tests.fake_confluence import FakeConfluence


@pytest.fixture
def run_menu(
    config: ConfluenceConfig, monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., list[str]]:
    """Run the menu with these answers; every one of them has to be asked for.

    Returns the prompts.
    """
    def run(*answers: str) -> list[str]:
        replies, prompts = iter(answers), []

        def reply(prompt: str = "") -> str:
            prompts.append(prompt)
            return next(replies)

        monkeypatch.setattr("builtins.input", reply)
        menu.run_menu(config)
        assert list(replies) == []
        return prompts
    return run


# ----------------------------------------------------------------------
# 2) Restore into a space that exists
# ----------------------------------------------------------------------

@pytest.mark.parametrize(("answers", "restored"), [
    (["2", "1", "DST", "n", "n", "0"], False),               # exists; restore into it? no
    (["2", "1", "DST", "n", "y", "WRONG", "0"], False),      # yes, but the wrong key
    (["2", "1", "DST", "n", "y", "DST", "", "0"], True),     # yes, and the right key
    (["2", "1", "DST", "", "", "0"], False),                 # Enter: a dry-run first
    (["2", "1", "", "0"], False),                            # no target key
])
def test_restore_into_an_existing_space_has_to_be_confirmed(
    wiki: FakeConfluence, backup: Callable, run_menu: Callable, answers: list[str], restored: bool,
) -> None:
    wiki.add_page("SRC", "One", "<p>1</p>")
    backup()
    wiki.add_space("DST")
    wiki.calls.clear()
    run_menu(*answers)
    assert any(method != "GET" for method, _ in wiki.calls) is restored
    assert len(wiki.in_space("DST")) == (2 if restored else 1)


def test_restore_into_a_new_space_asks_no_confirmation(
    wiki: FakeConfluence, backup: Callable, run_menu: Callable,
) -> None:
    wiki.add_page("SRC", "One", "<p>1</p>")
    backup()
    run_menu("2", "1", "NEW", "n", "", "0")
    assert wiki.titled("NEW", "One")


@pytest.mark.parametrize("old_state", [False, True])
def test_restore_that_goes_on_asks_no_confirmation(
    wiki: FakeConfluence, backup: Callable, restore: Callable, run_menu: Callable,
    capsys: pytest.CaptureFixture, old_state: bool,
) -> None:
    """README, Restore Safety: it goes on in the space it created, without --overwrite."""
    wiki.add_page("SRC", "One", "<p>1</p>")
    folder = backup()
    wiki.fail("POST", "/pages$", contains='"One"', status=403)
    assert restore(folder) is False
    if old_state:  # up to 1.0.2 the state did not say which space it is for
        Path(folder, "restore_progress.json").write_text('{"completed_phases": ["space"]}')
    run_menu("2", "1", "DST", "", "", "0")  # the dry-run that the menu offers first
    assert "nothing was written" in capsys.readouterr().out
    assert len(wiki.in_space("DST")) == 1
    run_menu("2", "1", "DST", "n", "", "0")
    assert wiki.titled("DST", "One")


def test_restore_with_damaged_state_is_an_error(
    wiki: FakeConfluence, backup: Callable, run_menu: Callable, capsys: pytest.CaptureFixture,
) -> None:
    Path(backup(), "id_maps.json").write_text('{"pages": {"1"')
    wiki.add_space("DST")
    run_menu("2", "1", "DST", "n", "", "0")
    assert "id_maps.json" in capsys.readouterr().err
    assert len(wiki.in_space("DST")) == 1


# ----------------------------------------------------------------------
# 2) The preview, and the restore for real after it
# ----------------------------------------------------------------------

@pytest.mark.parametrize(("answers", "restored"), [
    ([""], False), (["n"], False), (["No"], False), (["y", ""], True), (["YES", ""], True),
    (["yess", "n"], False), (["ok", "y", ""], True),  # not understood, so it is asked again
])
def test_preview_is_followed_by_the_question_for_the_real_restore(
    wiki: FakeConfluence, backup: Callable, run_menu: Callable, capsys: pytest.CaptureFixture,
    answers: list[str], restored: bool,
) -> None:
    """Enter makes a preview only. It ended with "Restore finished.", and there was no space."""
    wiki.add_page("SRC", "One", "<p>1</p>")
    backup()
    wiki.calls.clear()
    run_menu("2", "1", "NEW", "", *answers, "0")
    preview, _, rest = capsys.readouterr().out.partition("nothing was written")
    assert rest and "Restore finished" not in preview
    assert ("Restore finished" in rest) is restored
    assert any(method != "GET" for method, _ in wiki.calls) is restored
    assert bool(wiki.space("NEW")) is restored
    assert not restored or wiki.titled("NEW", "One")


@pytest.mark.parametrize(("answers", "restored"), [
    (["n"], False), (["y", "WRONG"], False), (["y", "NEW", ""], True),
])
def test_restore_after_the_preview_has_to_be_confirmed_like_any_other(
    wiki: FakeConfluence, backup: Callable, config: ConfluenceConfig,
    monkeypatch: pytest.MonkeyPatch, answers: list[str], restored: bool,
) -> None:
    """While the user reads the preview, somebody can create a space with this key."""
    replies = iter(["2", "1", "NEW", "", "y", *answers, "0"])

    def reply(prompt: str = "") -> str:
        if "for real" in prompt:
            wiki.add_space("NEW")
        return next(replies)

    wiki.add_page("SRC", "One", "<p>1</p>")
    backup()
    monkeypatch.setattr("builtins.input", reply)
    menu.run_menu(config)
    assert list(replies) == []
    assert len(wiki.in_space("NEW")) == (2 if restored else 1)


def test_preview_that_finds_a_problem_says_so_and_still_offers_the_restore(
    wiki: FakeConfluence, backup: Callable, run_menu: Callable, capsys: pytest.CaptureFixture,
) -> None:
    wiki.add_attachment(wiki.add_page("SRC", "One"), "a.txt", b"data")
    [file] = Path(backup(), "attachments").rglob("*a.txt")
    file.write_bytes(b"da")
    assert any("for real" in prompt for prompt in run_menu("2", "1", "NEW", "", "", "0"))
    shown = capsys.readouterr()
    assert "nothing was written" in shown.out and "not bring everything back" in shown.out
    assert wiki.space("NEW") is None
    run_menu("2", "1", "NEW", "", "y", "", "0")
    assert "Not everything was restored" in capsys.readouterr().err
    assert wiki.titled("NEW", "One")


@pytest.mark.parametrize("problem", ["exists", "lost", "damaged"])
def test_preview_that_did_not_get_through_offers_no_restore(
    wiki: FakeConfluence, backup: Callable, run_menu: Callable, capsys: pytest.CaptureFixture,
    problem: str,
) -> None:
    folder = backup()
    if problem == "exists":
        wiki.add_space("NEW")
    elif problem == "lost":
        wiki.fail("GET", "/api/v2/spaces$", drop=True, times=99)
    else:
        Path(folder, "labels.json").write_text("[{")  # read in the middle of the restore
    assert not any("for real" in prompt for prompt in run_menu("2", "1", "NEW", "", "", "0"))
    shown = capsys.readouterr()
    assert "preview" in shown.err
    assert "Restore finished" not in shown.out and "[OK]" not in shown.out


# ----------------------------------------------------------------------
# 7) Test the connection
# ----------------------------------------------------------------------

def test_connection_test_succeeds(run_menu: Callable, capsys: pytest.CaptureFixture) -> None:
    run_menu("7", "", "0")
    out = capsys.readouterr().out
    assert "Restore Robot" in out and "SRC: Source" in out and "3/3" in out


@pytest.mark.parametrize("path", ["/user/current$", "/api/v2/spaces$"])
@pytest.mark.parametrize("fault", [{"drop": True}, {"status": 401}])
def test_connection_test_reports_what_went_wrong(
    wiki: FakeConfluence, run_menu: Callable, capsys: pytest.CaptureFixture, path: str, fault: dict,
) -> None:
    """It ended the menu with a traceback in the very cases it is made for."""
    wiki.fail("GET", path, times=99, **fault)
    run_menu("7", "", "0")
    shown = capsys.readouterr()
    assert "failed" in shown.err
    assert "3/3" not in shown.out


def test_connection_test_notices_an_expired_login(
    wiki: FakeConfluence, run_menu: Callable, capsys: pytest.CaptureFixture,
) -> None:
    """With an old cookie Confluence answers, but as to an anonymous visitor."""
    wiki.fail("GET", "/user/current$", status=200, body={"type": "anonymous",
                                                        "displayName": "Anonymous"})
    run_menu("7", "", "0")
    shown = capsys.readouterr()
    assert "1/3" in shown.err
    assert "3/3" not in shown.out


# ----------------------------------------------------------------------
# 9) Clean up interrupted backups: the only thing here that deletes
# ----------------------------------------------------------------------

@pytest.fixture
def root(backup: Callable, config: ConfluenceConfig) -> Path:
    """BACKUP_ROOT with a finished backup, an interrupted one and other things."""
    finished = Path(backup())
    root = Path(config.backup_root)
    damaged = root / "SRC_20260102_000000"
    for folder in (root / "SRC_20260101_000000", damaged, root / "team-notes"):
        (folder / "attachments").mkdir(parents=True)
        (folder / "pages.json").write_text("[")
    (damaged / "manifest.json").write_text('{"complete": tr')  # may still be the only copy
    assert finished.parent == root
    return root


def names(root: Path) -> set[str]:
    return {path.name for path in root.iterdir()}


@pytest.mark.parametrize("answer", ["n", "", "yes please"])
def test_cleanup_deletes_nothing_without_a_yes(
    root: Path, run_menu: Callable, capsys: pytest.CaptureFixture, answer: str,
) -> None:
    before = names(root)
    run_menu("9", answer, "0")
    out = capsys.readouterr().out
    assert "SRC_20260101_000000" in out
    assert "team-notes" not in out and "SRC_20260102_000000" not in out
    assert names(root) == before


def test_cleanup_deletes_only_interrupted_backups(root: Path, run_menu: Callable) -> None:
    before = names(root)
    run_menu("9", "y", "", "0")
    assert before - names(root) == {"SRC_20260101_000000"}


def test_cleanup_leaves_a_backup_alone_that_was_not_listed(
    root: Path, config: ConfluenceConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the user decides, a scheduled backup can start or finish."""
    def decide(prompt: str) -> str:
        if "Delete" not in prompt:
            return ""
        (root / "SRC_20260103_000000").mkdir()
        (root / "SRC_20260101_000000" / "manifest.json").write_text("{}")
        return "y"

    before = names(root)
    monkeypatch.setattr("builtins.input", decide)
    menu._menu_cleanup(config)
    assert names(root) == before | {"SRC_20260103_000000"}


def test_cleanup_finds_nothing(
    backup: Callable, run_menu: Callable, capsys: pytest.CaptureFixture,
) -> None:
    backup()
    run_menu("9", "", "0")
    assert "No incomplete backups" in capsys.readouterr().out


def test_cleanup_tells_what_it_could_not_delete(
    root: Path, config: ConfluenceConfig, run_menu: Callable, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    monkeypatch.setattr(backup_module, "force_rmtree", lambda _: None)  # a file is in use
    assert cleanup_incomplete(config.backup_root) == []
    run_menu("9", "y", "", "0")
    assert "Could not delete" in capsys.readouterr().out
