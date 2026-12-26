"""Shared by every suite: the sandbox and process guards, repo on sys.path,
the real-schema guard, safe settings, data writes kept in the run dir.

First, before anything imports app code: tests run only inside the sandbox
scripts/test.sh starts, and may not start processes (tests/safety.py). A raw
`python -m pytest` stops here. tests/core/__init__.py repeats both, so
--noconftest cannot skip them.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.safety import allow_xdist_workers, install_process_guard, refuse_unless_sandboxed  # noqa: E402

refuse_unless_sandboxed(hard=False)
install_process_guard()

import pytest  # noqa: E402

from tests.mariadb_fixture import install_guard  # noqa: E402

install_guard()

# Root-level test_*.py are local, gitignored leftovers (real-page fixtures).
collect_ignore_glob = ["test_*.py"]


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    """The xdist controller may start its workers (the exact execnet
    bootstrap, nothing else). It never imports a test module; workers and
    single-process runs never get this."""
    if hasattr(config, "workerinput") or config.getoption("collectonly"):
        return
    distributed = config.getoption("dist", "no") != "no"
    _fit_to_connections(config, distributed)
    if distributed:
        allow_xdist_workers()


def _fit_to_connections(config, distributed):
    """Every test process holds pools on the MariaDB server the dev instance
    and evals share: start no more workers than its free connections hold,
    rather than failing hundreds of tests with 1040 Too many connections."""
    from tests.mariadb_fixture import processes_that_fit

    fits = processes_that_fit()
    if fits < 1:
        pytest.exit("MariaDB has no free connections for a test process (see tests/mariadb_fixture.py "
                    "CONNECTIONS_PER_PROCESS); end what holds them (an eval run?) and test again.", returncode=2)
    workers = len(config.getoption("tx") or ()) if distributed else 1
    if workers > fits:
        # xdist starts one worker per tx entry at session start.
        config.option.tx = config.option.tx[:fits]
        config.option.numprocesses = fits
        config.issue_config_time_warning(pytest.PytestConfigWarning(
            f"{workers} test workers would exceed MariaDB's free connections: running {fits}."), stacklevel=2)


@pytest.fixture(autouse=True, scope="session")
def _data_writes_go_to_the_run_dir(tmp_path_factory):
    """The tree under test is read-only in the sandbox. App files that live
    under ROOT/data (push keys, setup token, skills, provider caches) go to
    this run's temp dir instead, so no test touches a real tree's data."""
    from app import accounts, push
    from app.config import settings
    from app.sources import devin_stream, grok_version, ollama, ollama_access

    root = tmp_path_factory.mktemp("root")
    data = root / "data"
    (data / "desktop-releases").mkdir(parents=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(push, "_KEY_PATH", data / "vapid.json")
        patch.setattr(accounts, "SETUP_TOKEN_FILE", data / "setup-token")
        patch.setattr(settings, "skills_directory", str(data / "skills"))
        patch.setattr(grok_version, "CACHE_PATH", data / "grok-client-version.json")
        patch.setattr(devin_stream, "_DEBUG_LOG", data / "devin-stream-debug.log")
        patch.setattr(ollama, "ROOT", root)
        patch.setattr(ollama_access, "ROOT", root)
        yield data


@pytest.fixture(autouse=True)
def _usage_journal(monkeypatch, tmp_path):
    from app import usage_recovery

    monkeypatch.setattr(usage_recovery, "_DIRECTORY", tmp_path / "pending-usage")
    monkeypatch.setattr(usage_recovery, "_pending", {})
    monkeypatch.setattr(usage_recovery, "_settled", set())
    monkeypatch.setattr(usage_recovery, "_unreadable", False)


@pytest.fixture(autouse=True, scope="session")
def _no_search_time_page_reads():
    """web_search reads its top result pages for excerpts; tests fake the
    search client, not the page fetcher, so those reads would leave the
    machine. Tests of the excerpt step opt back in by patching the setting."""
    from app.config import settings

    saved = settings.web_search_excerpt_pages
    settings.web_search_excerpt_pages = 0
    yield
    settings.web_search_excerpt_pages = saved


@pytest.fixture(autouse=True, scope="session")
def _web_through_a_connector():
    """Web requests leave only through a user's connectors. Tests run as if
    every user picked one online connector (host 7, which the search area's
    scripted transport answers for); tests/core/search/test_egress.py covers
    the choice itself."""
    from app.search import egress

    saved = egress._selected, egress._ready
    egress._selected = lambda user_id: [(7, "203.0.113.7")]
    egress._ready = lambda user_id, host_id: True
    yield
    egress._selected, egress._ready = saved


@pytest.fixture(autouse=True, scope="session")
def _direct_tools_offered():
    """Coding agents get run_code as their only file and shell tool by default
    (settings.code_only_models); most tests script direct file and shell calls,
    so they run with the direct tools offered. Code-only tests opt back in."""
    from app.config import settings

    saved = settings.code_only_models
    settings.code_only_models = ""
    yield
    settings.code_only_models = saved


@pytest.fixture(autouse=True, scope="session")
def _production_oauth_refresh():
    """Dev's config turns pooled OAuth refresh off (production owns those
    tokens); tests run the production path against faked token endpoints."""
    from app.config import settings

    saved = settings.oauth_refresh_enabled
    settings.oauth_refresh_enabled = True
    yield
    settings.oauth_refresh_enabled = saved
