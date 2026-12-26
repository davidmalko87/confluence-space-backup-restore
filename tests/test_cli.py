# Tests for confluence_tool.cli: arguments, exit codes and the overwrite gate
import io
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from confluence_tool import cli
from tests.fake_confluence import FakeConfluence


def writes(wiki: FakeConfluence) -> list[tuple[str, str]]:
    """Return the requests that changed something in Confluence."""
    return [call for call in wiki.calls if call[0] != "GET"]


# ----------------------------------------------------------------------
# --overwrite: the only thing between a restore and an existing space
# ----------------------------------------------------------------------

@pytest.fixture
def existing(wiki: FakeConfluence, backup: Callable) -> str:
    """A backup of SRC with one page; the target space DST exists already."""
    wiki.add_page("SRC", "One", "<p>1</p>")
    folder = backup()
    wiki.add_space("DST")
    wiki.calls.clear()
    return folder


def test_existing_space_needs_the_flag(
    wiki: FakeConfluence, run_cli: Callable, existing: str,
) -> None:
    assert run_cli("--restore", existing, "--target-key", "DST") == 1
    assert writes(wiki) == []


@pytest.mark.parametrize(("typed", "code"), [("WRONG", 1), ("", 1), ("dst", 1), ("DST", 0)])
def test_operator_has_to_type_the_key(
    wiki: FakeConfluence, run_cli: Callable, existing: str, monkeypatch: pytest.MonkeyPatch,
    typed: str, code: int,
) -> None:
    monkeypatch.setattr(cli, "_has_operator", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: typed)
    assert run_cli("--restore", existing, "--target-key", "DST", "--overwrite") == code
    assert bool(writes(wiki)) is (code == 0)


def test_ctrl_d_at_the_prompt_is_no_confirmation(
    wiki: FakeConfluence, run_cli: Callable, existing: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def ctrl_d(*_: object) -> str:
        raise EOFError

    monkeypatch.setattr(cli, "_has_operator", lambda: True)
    monkeypatch.setattr("builtins.input", ctrl_d)
    assert run_cli("--restore", existing, "--target-key", "DST", "--overwrite") == 1
    assert writes(wiki) == []


def test_flag_is_enough_without_an_operator(
    wiki: FakeConfluence, run_cli: Callable, existing: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_has_operator", lambda: False)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("nobody is there to answer"))
    assert run_cli("--restore", existing, "--target-key", "DST", "--overwrite") == 0
    assert wiki.titled("DST", "One")


def test_dry_run_asks_nothing(
    wiki: FakeConfluence, run_cli: Callable, existing: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_has_operator", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("a dry-run changes nothing"))
    assert run_cli("--restore", existing, "--target-key", "DST", "--overwrite", "--dry-run") == 0
    assert writes(wiki) == []


@pytest.mark.parametrize("stdin", [subprocess.DEVNULL, subprocess.PIPE], ids=["null", "pipe"])
def test_scheduled_job_has_no_operator(stdin: int) -> None:
    """Windows calls the null device a terminal; the prompt then failed with EOFError."""
    result = subprocess.run(
        [sys.executable, "-c", "from confluence_tool.cli import confirm_overwrite as ask; "
         "print('confirmed' if ask('DOCS') else 'refused')"],
        stdin=stdin, capture_output=True, text=True, check=False, cwd=Path(__file__).parent.parent,
    )
    assert "confirmed" in result.stdout, result.stderr


def test_console_without_a_file_descriptor_has_an_operator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The console of an IDE says that it is a terminal, but there is no file behind it."""
    class IdeConsole(io.StringIO):
        """A stand-in for sys.stdin in an IDE."""

        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stdin", IdeConsole())
    assert cli._has_operator() is True


# ----------------------------------------------------------------------
# Arguments and exit codes
# ----------------------------------------------------------------------

def test_restore_without_target_key_is_exit_code_2(run_cli: Callable, existing: str) -> None:
    assert run_cli("--restore", existing) == 2


@pytest.mark.parametrize("flag", ["--backup", "--restore", "--validate", "--export-csv"])
@pytest.mark.parametrize("value", ["", " ", ",", " , ", "\r", "\t,\r\n"])
def test_empty_value_is_exit_code_2(
    wiki: FakeConfluence, run_cli: Callable, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, flag: str, value: str,
) -> None:
    """An unset variable in a cron line must not look like a finished backup."""
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("the menu was opened"))
    assert run_cli(flag, value, "--target-key", "DST") == 2
    assert flag in caplog.text
    assert wiki.calls == []


def test_list_shows_the_state_of_each_backup(
    wiki: FakeConfluence, backup: Callable, run_cli: Callable, capsys: pytest.CaptureFixture,
) -> None:
    folder = Path(backup())
    folder.with_name("SRC_20260101_000000").mkdir()
    assert run_cli("--list") == 0
    lines = {line.split()[1]: line for line in capsys.readouterr().out.splitlines()
             if line.strip()[:1].isdigit()}
    assert " complete " in lines[folder.name]
    assert " INCOMPLETE " in lines["SRC_20260101_000000"]
