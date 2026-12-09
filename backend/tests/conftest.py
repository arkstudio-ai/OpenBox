"""Shared test fixtures for all tests."""
import asyncio
import atexit
import json
import os
import shutil
import tempfile
from decimal import Decimal
from types import SimpleNamespace

# Hermetic configuration, before anything below imports core.config, litellm or main.
# A test sees only the config it sets up: no developer's private backend/openbox.json
# (the working directory's project file), ~/.config/openbox/openbox.json, OPENBOX_CONFIG
# or inline OPENBOX_CONFIG_CONTENT, and no backend/.env, which main.py loads on import
# and litellm in its DEV mode (find_dotenv from site-packages up to the checkout).
# Subprocesses a test starts inherit all of it. A test that needs file-based config
# uses the ``config_files`` fixture (or sets OPENBOX_CONFIG itself).
for _name in ("OPENBOX_CONFIG", "OPENAGENT_CONFIG", "OPENBOX_CONFIG_CONTENT", "OPENAGENT_CONFIG_CONTENT"):
    os.environ.pop(_name, None)
os.environ["OPENBOX_CONFIG_DISCOVERY"] = "off"
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ["LITELLM_MODE"] = "PRODUCTION"
# litellm otherwise fetches its model price map over the network when imported,
# which the model-call guard below does for every run.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import functools  # noqa: E402
import inspect  # noqa: E402
import ipaddress  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402
from db.base import Base, init_engine, close_engine, get_db_session  # noqa: E402
from tests.offline_wuying import pytest_runtest_protocol  # noqa: E402,F401

# The spool is the default recording sink. Unless the shell picked a spool
# directory, whatever tests emit lands in a throwaway one, never under
# backend/.openbox where no worker consumes it.
if not os.environ.get("TRAJECTORY_SPOOL_DIR"):
    _TEST_SPOOL_DIR = tempfile.mkdtemp(prefix="openbox-test-spool-")
    os.environ["TRAJECTORY_SPOOL_DIR"] = _TEST_SPOOL_DIR
    atexit.register(shutil.rmtree, _TEST_SPOOL_DIR, ignore_errors=True)

# Recording switches from the shell that started pytest. Before .env loading was
# switched off above, importing litellm or main.py loaded backend/.env for the rest
# of the run, and TRAJECTORY_RECORDING_ENABLED=true there turned recording on for
# tests written against the default; a test that sets one must not leak it either.
_SHELL_TRAJECTORY_ENV = {k: v for k, v in os.environ.items() if k.startswith("TRAJECTORY_")}


# -- No real model call from an offline test --------------------------------------
# A unit or replay test that reaches litellm without stubbing the call (the
# provider, ``stream_llm`` or the model function) would call a real provider
# with whatever key the shell has, or fail in the background and slow the
# test down. litellm's completion functions refuse such a call and the test
# errors at teardown, also when a background task (suggestions, a title)
# made it. A call stubbed below litellm passes: its SDK client or API base
# names a host no provider has (``*.invalid``, a loopback server). Any other
# test that means to call litellm opts in with the ``allow_litellm`` fixture.

class RealModelCall(Exception):
    """An offline test reached a real litellm completion."""


_OFFLINE_SUITES = (Path(__file__).parent / "unit", Path(__file__).parent / "replay")
_model_calls = SimpleNamespace(installed=False, allowed=True, refused=[])


def _stubbed_destination(kwargs) -> bool:
    client = kwargs.get("client")
    base = getattr(client, "base_url", None) if client is not None else kwargs.get("api_base")
    if not base:
        return False
    import httpx
    host = httpx.URL(str(base)).host
    if host == "localhost" or host.endswith(".invalid"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _guarded_model_call(name, original):
    def refuse(kwargs):
        if _model_calls.allowed or _stubbed_destination(kwargs):
            return
        call = f"litellm.{name}(model={kwargs.get('model')!r})"
        _model_calls.refused.append(call)
        raise RealModelCall(f"{call} reached litellm in an offline test; stub the model call, "
                            "or request the allow_litellm fixture")

    if inspect.iscoroutinefunction(original):
        async def entry(*args, **kwargs):
            refuse(kwargs)
            return await original(*args, **kwargs)
    else:
        def entry(*args, **kwargs):
            refuse(kwargs)
            return original(*args, **kwargs)
    return functools.wraps(original)(entry)


@pytest.fixture
def allow_litellm():
    """Let this test's litellm completions through the offline guard, whatever they call."""
    _model_calls.allowed = True


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    if not _model_calls.installed:
        # Production calls ``litellm.acompletion`` by attribute, so replacing it
        # here covers every caller; a test's own monkeypatch still wins.
        import litellm
        for name in ("completion", "acompletion"):
            setattr(litellm, name, _guarded_model_call(name, getattr(litellm, name)))
        _model_calls.installed = True
    path = Path(item.path)
    _model_calls.allowed = not any(path.is_relative_to(suite) for suite in _OFFLINE_SUITES)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    result = yield
    # Calls made after this (a task the test left running) count against the next test.
    refused, _model_calls.refused = _model_calls.refused, []
    _model_calls.allowed = False
    if refused:
        raise RealModelCall(f"{item.nodeid} made real model calls: {', '.join(refused)}")
    return result


def _production_kernel_extensions():
    """The plugins main.py registers (kernel_plugins.py); a test that wants none uses ``agent.extensions.use``."""
    from kernel_plugins import production_extensions
    return production_extensions()


@pytest.fixture(autouse=True)
def restore_cached_config():
    """Undo a test's in-place change to the process-wide cached config.

    ``core.config.get_config()`` returns one cached object. A test that sets a
    field on it directly (instead of through monkeypatch) used to leak that
    setting into every later test in the process: after test_memory_experiences
    set a per-desktop Wuying deployment, test_revision_review_guard's revisions
    were refused for want of a paid subscription, but only when both ran in one
    process. Monkeypatch has already undone its own changes when this runs.
    """
    import core.config
    cached = core.config._config
    snapshot = cached.model_copy(deep=True) if cached is not None else None
    yield
    if cached is None:
        if core.config._config is not None:
            # Loaded during the test: the next test loads its own copy.
            core.config._config = None
        return
    if core.config._config is cached and cached != snapshot:
        for name in type(cached).model_fields:
            setattr(cached, name, getattr(snapshot, name))


@pytest.fixture(autouse=True)
def kernel_extensions():
    """Every test starts with the production plugin set installed and leaves it installed."""
    from agent.extensions import use
    with use(_production_kernel_extensions()) as registry:
        yield registry


@pytest.fixture(autouse=True)
def trajectory_env_from_shell():
    """Tests see only the shell's TRAJECTORY_* values; a test that records sets its own.

    Plain os.environ, not monkeypatch: requesting monkeypatch here would set it
    up before every test's own fixtures and so undo its patches after their
    teardowns, which then run against whatever the test had patched in.
    """
    for key in [k for k in os.environ if k.startswith("TRAJECTORY_") and k not in _SHELL_TRAJECTORY_ENV]:
        del os.environ[key]
    os.environ.update(_SHELL_TRAJECTORY_ENV)


@pytest.fixture(autouse=True)
def query_vector_isolation():
    """No query embedding cached in one test answers the next (each test fakes its own provider)."""
    from memory import retrieval
    retrieval._query_vector_cache.clear()
    yield
    retrieval._query_vector_cache.clear()


@pytest.fixture(autouse=True)
async def recall_ahead_isolation():
    """No recall started early in one test is left for the next to adopt.

    ``memory.recall_ahead.start`` keeps one background recall per claimed input
    in a module-level map. A test that claims inputs without running the turn
    (the Inbox tests) would leave the entry there, and its task running on the
    session-wide loop into the next test.
    """
    yield
    from memory import recall_ahead
    entries = list(recall_ahead._early.values())
    recall_ahead._early.clear()
    pending = [entry.task for entry in entries if entry.task is not None and not entry.task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.fixture(autouse=True)
def transcript_parity_off():
    """No sampled parity check runs behind a test (test_transcript_writer turns it on).

    Plain assignment, not monkeypatch, for the reason trajectory_env_from_shell
    gives: a module's own autouse fixture would otherwise tear down while the
    test's patches are still in place (test_desktop_events purges through a
    patched-out database).
    """
    from session import transcript_writer
    sampled = transcript_writer._sampled
    transcript_writer._sampled = lambda rate: False
    yield
    transcript_writer._sampled = sampled


@pytest.fixture(autouse=True)
def shutdown_flag_isolation():
    """No test leaves the process marked as shutting down (``session.status.abort_all``) for the next."""
    yield
    from session import status
    status._shutting_down = False


@pytest.fixture(autouse=True)
def memory_orchestrator_bindings():
    """No reader patched on ``memory.retrieval`` stays bound in ``memory.orchestrator``.

    The orchestrator binds ``search_memory`` and the other retrieval readers
    when it is first imported. Tests patch them on ``memory.retrieval``; if a
    test's patch by dotted name (``"memory.orchestrator._stable_background"``)
    is that first import, the patched reader is bound there for the rest of
    the process, since monkeypatch restores only ``memory.retrieval``. Import
    the orchestrator before any test patches.
    """
    import memory.orchestrator  # noqa: F401


@pytest.fixture(autouse=True)
def event_fold_isolation():
    """No fold cached in one test is offered to the next.

    With OPENBOX_VERIFY_EVENT_FOLD=1 every fold a test loads is also compared
    with a full replay by the frozen projectors (tests/unit/event_fold_oracle).
    """
    from session import fold_cache
    fold_cache.clear_event_fold_cache()
    previous = fold_cache._FOLD_VERIFIER, fold_cache.FOLD_CACHE_MIN_EVENTS
    if os.environ.get("OPENBOX_VERIFY_EVENT_FOLD") == "1":
        from tests.unit.event_fold_oracle import verify_fold_against_oracle
        fold_cache._FOLD_VERIFIER = verify_fold_against_oracle
        # Cache every Session, so later loads take the incremental path.
        fold_cache.FOLD_CACHE_MIN_EVENTS = 1
    yield
    fold_cache._FOLD_VERIFIER, fold_cache.FOLD_CACHE_MIN_EVENTS = previous
    fold_cache.clear_event_fold_cache()


@pytest.fixture(scope="session")
def event_loop():
    """Create a session-scoped event loop."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(autouse=True)
async def settle_inbox_wakes():
    """Let the local Inbox wake a finished run schedules end inside the test that ran it.

    ``agent.inbox.schedule_inbox_wake`` starts it as a fire-and-forget task. On the
    session-wide event loop it would otherwise run into the next test, which may
    already use another database (the in-memory one loses its tables if the
    shared connection is replaced under it).
    """
    yield
    pending = [task for task in asyncio.all_tasks()
               if task.get_name().startswith("agent-inbox-dispatch:") and not task.done()]
    if pending:
        await asyncio.wait(pending, timeout=10)


@pytest.fixture(autouse=True)
async def ensure_test_db():
    """Ensure a test database engine exists for every test.

    Re-initializes if the engine was closed (e.g., by integration test teardown).
    """
    from db.base import _engine
    if _engine is None:
        engine = init_engine("sqlite+aiosqlite:///:memory:")
        import db.models  # noqa: F401
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)


@pytest.fixture
async def db_session():
    """Get a test database session."""
    async with get_db_session() as session:
        yield session


@pytest.fixture(scope="session")
def legacy_rates_file(tmp_path_factory):
    from billing.pricing import bundled_catalogue

    rates = bundled_catalogue()
    rates["credits_per_cny"] = "1"
    path = tmp_path_factory.mktemp("legacy-video-denomination") / "rates.json"
    path.write_text(json.dumps(rates))
    return path


@pytest.fixture
def legacy_credit_denomination(monkeypatch, legacy_rates_file):
    """Run original tariff tests using a 1-credit/CNY test catalogue."""
    from billing import plans

    load_plans = plans._load

    def legacy_plans(path):
        catalog = load_plans(path)
        original_grants = {"free": Decimal(10), "pro": Decimal(280), "max": Decimal(1680)}
        terms = [plan.model_copy(update={
            "credits": original_grants[plan.id], "monthly_video_credits": None,
            "signup_video_credits": None, "signup_gift_credits": Decimal(4) if plan.id == "free" else Decimal(0),
        }) for plan in catalog.plans]
        return catalog.model_copy(update={
            "plans": terms, "topup": catalog.topup.model_copy(update={"credits_per_yuan": "1"}),
        })

    monkeypatch.setenv("BILLING_RATES_FILE", str(legacy_rates_file))
    monkeypatch.setattr(plans, "_load", legacy_plans)


@pytest.fixture
def config_files(tmp_path, monkeypatch):
    """Opt in to file-based config, found in this test's own directories, never the developer's.

    Discovery of the global and project files is on again: ``global_file`` is
    ``$XDG_CONFIG_HOME/openbox/openbox.json`` and the working directory is ``project_dir``,
    whose ``openbox.json`` is the project file. The test writes whichever it needs (and may
    set OPENBOX_CONFIG or OPENBOX_CONFIG_CONTENT too); the cached config is dropped, so the
    next ``get_config()`` reads them, and restored afterwards.
    """
    import core.config
    home, project = tmp_path / "xdg-config", tmp_path / "project"
    (home / "openbox").mkdir(parents=True)
    project.mkdir()
    monkeypatch.delenv("OPENBOX_CONFIG_DISCOVERY", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.chdir(project)
    monkeypatch.setattr(core.config, "_config", None)
    return SimpleNamespace(global_file=home / "openbox" / "openbox.json", project_dir=project,
                           project_file=project / "openbox.json")


@pytest.fixture
def video_gateway_config(monkeypatch):
    """Portable video protocol contracts, independent of private openbox.json."""
    from core.config import OpenBoxConfig

    config = OpenBoxConfig.model_validate({
        "provider": {"test": {"api_key": "test-only", "base_url": "https://video.invalid"}},
        "video_generation": {"provider": "test", "channel_providers": {"sd2": "test", "task": "test"},
            "models": [
                {"id": "MiniMax-H3", "channel": "sd2", "wire_shape": "size",
                 "resolutions": ["480p", "512p", "768p", "2k"], "ratios": ["9:16", "16:9"], "duration_range": [4, 30]},
                {"id": "wan3.0-video", "channel": "sd2", "wire_shape": "metadata",
                 "resolutions": ["480p", "720p", "1080p"], "duration_range": [2, 30]},
                {"id": "doubao-seedance-2-0-260128", "channel": "sd2", "wire_shape": "metadata",
                 "resolutions": ["720p", "1080p"], "duration_range": [4, 15]},
            ]},
    })
    monkeypatch.setattr("core.config.get_config", lambda: config)
    return config
