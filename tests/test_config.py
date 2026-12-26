# Tests for confluence_tool.config: validation, normalization and reading a .env file
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from confluence_tool.config import ConfluenceConfig, load_config

ENV_EXAMPLE = Path(__file__).parent.parent / ".env.example"


def _cfg(**kw):
    base = dict(confluence_url="https://acme.atlassian.net/wiki",
                email="me@example.com", api_token="tok")
    base.update(kw)
    return ConfluenceConfig(**base)


def test_valid_config_has_no_errors():
    assert _cfg().validate() == []


def test_url_gets_wiki_suffix_appended():
    c = _cfg(confluence_url="https://acme.atlassian.net")
    assert c.validate() == []
    assert c.confluence_url == "https://acme.atlassian.net/wiki"


def test_url_trailing_slash_stripped():
    c = _cfg(confluence_url="https://acme.atlassian.net/wiki/")
    c.validate()
    assert c.confluence_url == "https://acme.atlassian.net/wiki"


@pytest.mark.parametrize("url", [
    "acme.atlassian.net",
    "acme.atlassian.net/wiki",
    "https://acme.atlassian.net/wiki/spaces/DOCS",
    "https://acme.atlassian.net/wiki/spaces/DOCS/overview/",
])
def test_url_that_can_not_work_is_error(url: str) -> None:
    assert any("CONFLUENCE_URL" in e for e in _cfg(confluence_url=url).validate())


@pytest.mark.parametrize("url", [
    "HTTPS://acme.atlassian.net", " http://127.0.0.1:8090/wiki/ ", "http://localhost",
    "HTTP://LocalHost:8090/wiki", "http://[::1]:8090/wiki",
])
def test_unusual_url_that_works_is_accepted(url: str) -> None:
    assert _cfg(confluence_url=url).validate() == []


@pytest.mark.parametrize("url", [
    "http://acme.atlassian.net/wiki", "HTTP://acme.atlassian.net", "acme.atlassian.net",
    "http://192.168.1.20:8090", "http://localhost.acme.net", "http://127.0.0.1.acme.net/wiki",
    "http://localhost:80@acme.net/wiki", "http://[::1", "ftp://localhost",
])
def test_url_that_would_send_the_login_unencrypted_is_error(url: str) -> None:
    """The message of 1.0.3 even offered http://."""
    [problem] = _cfg(confluence_url=url).validate()
    assert "CONFLUENCE_URL" in problem and "https://" in problem and "unencrypted" in problem
    assert "http://" not in problem


def test_missing_url_is_error():
    c = _cfg(confluence_url="")
    assert any("CONFLUENCE_URL" in e for e in c.validate())


def test_token_without_email_is_error():
    c = _cfg(email="")
    assert any("CONFLUENCE_EMAIL" in e for e in c.validate())


def test_no_auth_is_error():
    c = _cfg(api_token="", email="", cookie_header="")
    assert any("API_TOKEN" in e or "COOKIE" in e for e in c.validate())


def test_cookie_auth_is_accepted():
    c = _cfg(api_token="", email="", cookie_header="session=abc")
    assert c.validate() == []


def test_page_size_bounds():
    assert any("PAGE_SIZE" in e for e in _cfg(page_size=0).validate())
    assert any("PAGE_SIZE" in e for e in _cfg(page_size=251).validate())
    assert _cfg(page_size=250).validate() == []


@pytest.mark.parametrize(("setting", "good", "bad"), [
    ("max_retries", 1, 0),
    ("max_retries", 5, -2),
    ("read_timeout", 0, -5),
    ("api_delay", 0, -1.0),
    ("api_delay", 0.5, float("nan")),
    ("api_delay", 0.5, float("inf")),
    ("chunk_size", 1, 0),
    ("native_export_timeout", 1, 0),
])
def test_number_that_can_not_work_is_error(setting: str, good: float, bad: float) -> None:
    """CHUNK_SIZE=0 saved every attachment as an empty file, in a "complete" backup."""
    assert _cfg(**{setting: good}).validate() == []
    [problem] = _cfg(**{setting: bad}).validate()
    assert setting.upper() in problem


def test_body_format_validated():
    assert any("BODY_FORMAT" in e for e in _cfg(body_format="view").validate())
    assert _cfg(body_format="atlas_doc_format").validate() == []


def test_site_origin_and_slug():
    c = _cfg(confluence_url="https://acme.atlassian.net/wiki")
    c.validate()
    assert c.site_origin == "https://acme.atlassian.net"
    assert c.site_slug == "acme"


# ----------------------------------------------------------------------
# load_config
# ----------------------------------------------------------------------

@pytest.fixture
def env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """Write a .env file and return its path."""
    # load_dotenv writes to os.environ. Only what monkeypatch has set once is taken
    # out again after the test.
    for name in re.findall(r"^([A-Z_]+)=", ENV_EXAMPLE.read_text(encoding="utf-8"), re.M):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)

    def write(extra: str = "", name: str = ".env") -> str:
        path = tmp_path / name
        path.write_text(
            "CONFLUENCE_URL=https://acme.example/\nCONFLUENCE_EMAIL=me@example.com\n"
            f"CONFLUENCE_API_TOKEN=tok\n{extra}\n", encoding="utf-8",
        )
        return str(path)
    return write


def test_load_config_reads_the_file(env_file: Callable) -> None:
    env_file("PAGE_SIZE=50\nAPI_DELAY=0.5\nINCLUDE_COMMENTS=no\nINCLUDE_VERSIONS=YES\n"
             "NATIVE_EXPORT=1\nBODY_FORMAT= Storage \nBACKUP_ROOT=/data/backups  # nightly")
    config = load_config()  # ./.env of the current folder
    assert config.confluence_url == "https://acme.example/wiki"
    assert (config.page_size, config.api_delay) == (50, 0.5)
    assert (config.include_comments, config.include_versions, config.native_export) == (
        False, True, True)
    assert (config.body_format, config.backup_root) == ("storage", "/data/backups")


def test_load_config_takes_another_file(env_file: Callable) -> None:
    assert load_config(env_file("PAGE_SIZE=7", name="other.env")).page_size == 7


def test_exported_variable_wins_over_the_file(
    env_file: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PAGE_SIZE", "99")
    assert load_config(env_file("PAGE_SIZE=7")).page_size == 99


def test_on_off_setting_is_off_unless_it_says_on(env_file: Callable) -> None:
    config = load_config(env_file("CONFLUENCE_VERIFY_SSL=\nINCLUDE_ATTACHMENTS=maybe"))
    assert (config.verify_ssl, config.include_attachments) == (False, False)


def test_blank_number_means_the_default(env_file: Callable) -> None:
    config = load_config(env_file("PAGE_SIZE=\nAPI_DELAY= \nREAD_TIMEOUT="))
    assert (config.page_size, config.api_delay, config.read_timeout) == (250, 0.2, 30)


@pytest.mark.parametrize("line", [
    "PAGE_SIZE=25O", "MAX_RETRIES=five", "READ_TIMEOUT=30s", "API_DELAY=0,5", "CHUNK_SIZE=8MB",
    "NATIVE_EXPORT_TIMEOUT=1h", "CHUNK_SIZE=0", "PAGE_SIZE=500", "BODY_FORMAT=view",
])
def test_bad_value_is_reported_and_not_replaced(
    env_file: Callable, capsys: pytest.CaptureFixture, line: str,
) -> None:
    with pytest.raises(SystemExit) as stop:
        load_config(env_file(line))
    assert stop.value.code == 1
    assert line.split("=")[0] in capsys.readouterr().out


def test_all_bad_values_are_reported_at_once(
    env_file: Callable, capsys: pytest.CaptureFixture,
) -> None:
    with pytest.raises(SystemExit):
        load_config(env_file("PAGE_SIZE=lots\nAPI_DELAY=-1\nMAX_RETRIES=0"))
    out = capsys.readouterr().out
    assert "PAGE_SIZE" in out and "lots" in out and "API_DELAY" in out and "MAX_RETRIES" in out


def test_missing_file_exits_with_1(
    env_file: Callable, tmp_path: Path, capsys: pytest.CaptureFixture,
) -> None:
    with pytest.raises(SystemExit) as stop:
        load_config(str(tmp_path / "nowhere.env"))
    assert stop.value.code == 1
    assert "Config file not found" in capsys.readouterr().out


def test_env_example_holds_the_defaults_of_the_code(env_file: Callable) -> None:
    template = ENV_EXAMPLE.read_text(encoding="utf-8").replace("API_TOKEN=", "API_TOKEN=tok")
    Path(".env").write_text(template, encoding="utf-8")
    config = load_config()
    assert config == ConfluenceConfig(
        confluence_url="https://your-domain.atlassian.net/wiki", email="your-email@example.com",
        api_token="tok",
    )
