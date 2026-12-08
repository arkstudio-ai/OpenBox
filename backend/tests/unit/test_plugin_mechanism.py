"""Latent defects of the plugin mechanism found by the 2026-11-29 review, one section per item.

Most need a second plugin, or a plugin with a bug, to show: each test registers
a probe plugin into its own registry (``agent.extensions.use``) and shows what
the kernel does with it. The production plugin set behaves as before.
"""
import pytest

from agent import extensions as ext
from tests.unit.test_agent_inbox import _seed
from tests.unit.test_run_fencing_api import loop_harness, state  # noqa: F401


@pytest.fixture
async def own_database(tmp_path, ensure_test_db):
    """A database of this test's own: Inbox recovery scans every session, and the driver's
    monitors open concurrent transactions, which the shared in-memory connection cannot."""
    from db.base import Base, close_engine, init_engine
    await close_engine()
    engine = init_engine(f"sqlite+aiosqlite:///{tmp_path / 'plugins.sqlite'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield
    await close_engine()


class _Plugin:
    """A probe plugin: ``register`` is the callable it is built with."""

    def __init__(self, name, register):
        self.name, self._register = name, register

    def register(self, registry):
        self._register(registry)


# ---------------------------------------------------------------------------
# Items 1 and 2: a context provider's open_run and claimed hooks
# ---------------------------------------------------------------------------


class _ContextRun:
    def __init__(self, name, closed):
        self.name, self.closed = name, closed

    def prefetch(self, turn):
        return None

    async def contribute(self, step):
        return None

    async def unavailable(self, step, error):
        return None

    def close(self):
        self.closed.append(self.name)


class _Provider:
    failure = ext.CONTEXT_FAILURE_SKIP
    time_limit = None

    def __init__(self, name, log, *, open_fails=False, claim_fails=False):
        self.name, self.log = name, log
        self.open_fails, self.claim_fails = open_fails, claim_fails

    def open_run(self, session_id):
        if self.open_fails:
            raise RuntimeError(f"{self.name} cannot open")
        return _ContextRun(self.name, self.log)

    def claimed(self, lease, batch):
        self.log.append(("claimed", self.name))
        if self.claim_fails:
            raise RuntimeError(f"{self.name} cannot start early")


def _providers(*providers):
    def register(registry):
        for provider in providers:
            registry.add_context_provider(provider)
    return ext.KernelExtensions().add(_Plugin("probe.context", register))


async def test_a_context_provider_that_cannot_open_fails_the_run_and_releases_what_it_holds(state, loop_harness):
    from agent.driver import reserve_run
    from session.session import create_user_message, get_session
    closed = []
    message = await create_user_message("s1", "hello", model="openai/gpt-4o", user_id="u1")
    with ext.use(_providers(_Provider("opens", closed), _Provider("fails", closed, open_fails=True))):
        lease = await reserve_run("s1", "u1", trigger_message_id=message.id)
        try:
            result = await loop_harness.loop.run_loop("s1", user_id="u1", lease=lease)
            released = lease._closed
        finally:
            if not lease._closed:  # what the run left behind before the fix: a renewing lease
                await lease.release(session_status="idle")
    assert result is None and released
    # The run the first provider opened is closed again; the Session is no longer busy.
    assert closed == ["opens"]
    assert (await get_session("s1", user_id="u1")).status != "busy"


async def test_a_failing_claimed_hook_still_hands_the_claimed_input_to_its_run(own_database, monkeypatch):
    from agent import inbox
    user_id, _project_id, session_id, _other = await _seed()
    receipt = await inbox.accept_inbox_item(session_id=session_id, user_id=user_id, delivery="followup",
                                            prompt="wake")
    log, driven, reserved = [], [], []
    reserve_and_claim = inbox._reserve_and_claim

    async def tracked(*args):
        claimed = await reserve_and_claim(*args)
        if claimed is not None:
            reserved.append(claimed[0])
        return claimed

    async def drive(lease, batch):
        driven.append(lease.run_id)
        await inbox.settle_claimed_inbox_items(lease, result_message_id=None, outcome="succeeded")
        await lease.release(session_status="idle")

    monkeypatch.setattr(inbox, "_reserve_and_claim", tracked)
    monkeypatch.setattr(inbox, "_drive_claimed", drive)
    registry = _providers(_Provider("fails", log, claim_fails=True), _Provider("later", log))
    try:
        with ext.use(registry):
            run_id = await inbox.wake_inbox_session(session_id, user_id)
            await inbox.quiesce_inbox_tasks(timeout=5)
    finally:
        for lease in reserved:
            if not lease._closed:  # before the fix the reservation leaked, still renewing
                await lease.release(session_status="idle")
    assert run_id is not None and driven == [run_id]
    # One provider's failure skips only its own head start.
    assert log == [("claimed", "fails"), ("claimed", "later")]
    assert (await inbox.get_inbox_item(receipt.id, user_id=user_id)).state == "settled"


# ---------------------------------------------------------------------------
# Item 8: a classifier that raises has no opinion
# ---------------------------------------------------------------------------


class _Spent(Exception):
    pass


class _BrokenClassifier:
    name = "probe.broken"

    def classify(self, error):
        raise RuntimeError("classifier bug")


class _SpentClassifier:
    name = "probe.spent"

    def classify(self, error):
        return ext.Refusal(ext.Outcome.END_TURN, "SPENT", str(error)) if isinstance(error, _Spent) else None


def _classifiers(*classifiers):
    def register(registry):
        for classifier in classifiers:
            registry.add_outcome_classifier(classifier)
    return ext.KernelExtensions().add(_Plugin("probe.outcomes", register))


def test_a_raising_classifier_is_skipped_and_the_next_one_answers():
    with ext.use(_classifiers(_BrokenClassifier(), _SpentClassifier())):
        assert ext.refusal_of(_Spent("over")).code == "SPENT"
        assert ext.outcome_of(_Spent("over")) is ext.Outcome.END_TURN
        assert ext.outcome_of(ValueError("plain")) is None
        assert ext.refused(ValueError("plain")) is None


async def test_a_raising_classifier_does_not_replace_the_runs_error(state, loop_harness, monkeypatch):
    from agent.driver import get_driver_state, reserve_run
    from session.session import create_user_message

    async def start_fails(r):
        raise ValueError("the run's own error")

    monkeypatch.setattr(loop_harness.loop, "_start_run", start_fails)
    message = await create_user_message("s1", "hello", model="openai/gpt-4o", user_id="u1")
    with ext.use(_classifiers(_BrokenClassifier())):
        lease = await reserve_run("s1", "u1", trigger_message_id=message.id)
        result = await loop_harness.loop.run_loop("s1", user_id="u1", lease=lease)
    # The ordinary error path ran: the run is preserved for recovery, not released as an error.
    assert result is None
    driver = await get_driver_state("s1")
    assert driver.phase != "idle" and driver.generation == lease.generation


# ---------------------------------------------------------------------------
# Item 7: generic tool error handlers re-raise what stops the call
# ---------------------------------------------------------------------------


class _Held(Exception):
    pass


class _HoldClassifier:
    name = "probe.hold"

    def classify(self, error):
        return ext.Refusal(ext.Outcome.ABORT, "HELD", str(error)) if isinstance(error, _Held) else None


def _stopping_registry():
    """Two plugin exceptions that stop a call; no stage declares either in ``propagates``."""
    return _classifiers(_HoldClassifier(), _SpentClassifier())


def _allowing_hooks():
    from agent.hooks import ToolHooks
    hooks = ToolHooks("s", "u")

    async def allow(*_args, **_kwargs):
        return None
    hooks.authorize_tool = allow
    return hooks


@pytest.mark.parametrize("stop", [_Held, _Spent])
async def test_tool_hooks_re_raise_an_exception_whose_outcome_stops_the_call(stop):
    from tool.tool import ToolContext

    async def body(args, ctx):
        raise stop("stopped by a plugin")

    with ext.use(_stopping_registry()):
        with pytest.raises(stop):
            await _allowing_hooks().wrap_execute("probe", body, {}, ToolContext(session_id="s", user_id="u"),
                                                 part_id="part-1")
        # An exception with no such outcome is still the tool's own error.

        async def broken(args, ctx):
            raise RuntimeError("ordinary failure")
        result = await _allowing_hooks().wrap_execute("probe", broken, {}, ToolContext(session_id="s", user_id="u"),
                                                      part_id="part-2")
    assert result.title == "Error in probe" and result.output == "ordinary failure"


async def test_batch_re_raises_a_childs_exception_whose_outcome_stops_the_call(state):
    from pydantic import BaseModel
    from tests.unit.test_batch_parallel_safety import _batch_ctx
    from tool.batch import batch_tool
    from tool.tool import define_tool

    class Args(BaseModel):
        pass

    async def held(args, ctx):
        raise _Held("child held")

    ctx = await _batch_ctx(_tool_execution_lookup={"held": define_tool(
        "held", description="x", parameters=Args, execute=held, sandbox_required=False)})
    with ext.use(_stopping_registry()), pytest.raises(_Held):
        await batch_tool.execute({"invocations": [{"tool": "held", "parameters": {}}]}, ctx)


async def test_the_overflow_write_re_raises_an_exception_whose_outcome_stops_the_call():
    from tool import truncation

    class Files:
        async def write_file(self, path, text):
            raise _Held("held during the overflow write")

    directory = "/tmp/openbox-tool-output/session_1"
    with ext.use(_stopping_registry()), pytest.raises(_Held):
        await truncation._write_overflow(Files(), "long output", directory)

    class Broken:
        async def write_file(self, path, text):
            raise OSError("disk full")
    assert await truncation._write_overflow(Broken(), "long output", directory) is None


# ---------------------------------------------------------------------------
# Item 3: a registration is checked against its interface, pairs included
# ---------------------------------------------------------------------------


class _HoldWithoutHeld:
    """A hold check missing ``held``: the lease monitor's periodic check would raise AttributeError."""

    name = "probe.hold"

    async def held_locked(self, db, session, point, *, lock=False, claims=()):
        return None

    async def require_locked(self, db, session, point, *, lock=False, claims=()):
        return None

    async def require(self, session_id, user_id, point, *, abort=None):
        return None


def test_a_hold_check_without_held_is_refused_when_it_is_registered():
    with pytest.raises(TypeError, match="hold check 'probe.hold' lacks held"):
        ext.KernelExtensions().add_hold_check(_HoldWithoutHeld())
    # Inherited Protocol stubs are not an implementation either.

    class Inherits(_HoldWithoutHeld, ext.HoldCheck):
        pass
    with pytest.raises(TypeError, match="lacks held"):
        ext.KernelExtensions().add_hold_check(Inherits())
    # Through a plugin, the message names it.
    with pytest.raises(TypeError, match="plugin 'probe.plugin': hold check 'probe.hold' lacks held"):
        ext.KernelExtensions().add(_Plugin("probe.plugin", lambda registry: registry.add_hold_check(
            _HoldWithoutHeld())))


async def _hook(*_args, **_kwargs):
    return None


def _hooks(*names):
    return {name: _hook for name in names}


@pytest.mark.parametrize("defined, missing", [
    (("verify_locked",), "applied_locked, apply_failed_locked"),
    (("verify_locked", "applied_locked"), "apply_failed_locked"),
    (("detachable",), "finish_detached_locked"),
    (("resumes_through_inbox",), "queue_resume_locked"),
])
def test_a_question_interaction_defines_both_halves_of_a_pair(defined, missing):
    from types import SimpleNamespace
    interaction = SimpleNamespace(name="probe.questions", **_hooks(*defined))
    with pytest.raises(TypeError, match=f"defines {defined[0]} without {missing}"):
        ext.KernelExtensions().add_question_interaction(interaction)


def test_complete_pairs_and_unpaired_hooks_register():
    from types import SimpleNamespace
    registry = ext.KernelExtensions()
    registry.add_question_interaction(SimpleNamespace(name="probe.full", **_hooks(
        "verify_locked", "applied_locked", "apply_failed_locked", "detachable", "finish_detached_locked",
        "resumes_through_inbox", "queue_resume_locked")))
    registry.add_question_interaction(SimpleNamespace(name="probe.notices", **_hooks("waiting_locked")))
    registry.add_approval_interaction(SimpleNamespace(name="probe.approvals", **_hooks("register", "consume")))
    with pytest.raises(TypeError, match="defines register without consume"):
        registry.add_approval_interaction(SimpleNamespace(name="probe.binds", **_hooks("register")))


def test_a_stage_declares_exception_types_in_propagates():
    from types import SimpleNamespace
    with pytest.raises(TypeError, match="propagates must list exception types"):
        ext.KernelExtensions().add_tool_guard(SimpleNamespace(name="probe.guard", check=_hook,
                                                              propagates=_Held))


def test_every_production_registration_is_complete():
    import kernel_plugins
    registry = kernel_plugins.production_extensions()
    assert [plugin.name for plugin in registry.plugins][0] == "tool.builtin"


# ---------------------------------------------------------------------------
# Item 14: a claim nothing carries out is refused
# ---------------------------------------------------------------------------


async def test_a_claim_no_registered_participant_carries_out_is_refused_before_anything_is_written(own_database):
    from agent.driver import get_driver_state, reserve_run
    _user_id, _project_id, session_id, _other = await _seed()
    with ext.use(ext.KernelExtensions()), pytest.raises(ValueError, match="probe/unknown"):
        await reserve_run(session_id, _user_id, claims=(ext.Claim("probe", "unknown", "x"),))
    assert await get_driver_state(session_id) is None


async def test_a_task_resume_claim_without_the_task_participant_is_refused(own_database):
    import kernel_plugins
    from agent.driver import get_driver_state, reserve_run
    from assistant.plugin import UNLINKED, resume_claim
    with ext.use(kernel_plugins.production_extensions()):
        assert ext.handled_claim_kinds() >= {(UNLINKED.plugin, UNLINKED.kind), ("assistant", "task_resume")}
    production = kernel_plugins.production_extensions()
    production.run_participants = tuple(item for item in production.run_participants
                                        if item.name != "assistant.control")
    _user_id, _project_id, session_id, _other = await _seed()
    # Without it the command would stay accepted and every recovery pass would reserve it again.
    with ext.use(production), pytest.raises(ValueError, match="assistant/task_resume"):
        await reserve_run(session_id, _user_id, claims=(resume_claim("command-1"),))
    assert await get_driver_state(session_id) is None


# ---------------------------------------------------------------------------
# Item 4: the Inbox asks the registered hold checks, and recovery isolates sessions
# ---------------------------------------------------------------------------


class _InboxHold:
    """A second product's hold check: held at the Inbox claim, refusing at reservation or delivery."""

    name = "probe.inbox_hold"

    def __init__(self, *, held_at_claim=(), refuse_reserve=None, refuse_delivery=None):
        self.held_at_claim, self.refuse_reserve = set(held_at_claim), dict(refuse_reserve or {})
        self.refuse_delivery = refuse_delivery
        self.points = []

    async def held_locked(self, db, session, point, *, lock=False, claims=()):
        self.points.append(point)
        return "held" if point is ext.HoldPoint.INPUT_CLAIM and session.id in self.held_at_claim else None

    async def require_locked(self, db, session, point, *, lock=False, claims=()):
        self.points.append(point)
        if point is ext.HoldPoint.RUN_RESERVE and session.id in self.refuse_reserve:
            raise self.refuse_reserve[session.id]

    async def held(self, session_id, user_id, point):
        return None

    async def require(self, session_id, user_id, point, *, abort=None):
        self.points.append(point)
        if point is ext.HoldPoint.ATTACHMENTS and self.refuse_delivery is not None:
            raise self.refuse_delivery


def _holding(check):
    def register(registry):
        registry.add_hold_check(check)
        registry.add_outcome_classifier(_HoldClassifier())
    return ext.KernelExtensions().add(_Plugin("probe.holds", register))


@pytest.fixture
def fake_drive(monkeypatch):
    """The Inbox driver task without the model: settle the claimed input and release."""
    from agent import inbox
    driven = []

    async def drive(lease, batch):
        driven.append(lease.session_id)
        await inbox.settle_claimed_inbox_items(lease, result_message_id=None, outcome="succeeded")
        await lease.release(session_status="idle")

    monkeypatch.setattr(inbox, "_drive_claimed", drive)
    return driven


async def _accepted(prompt="wake"):
    from agent import inbox
    user_id, _project_id, session_id, _other = await _seed()
    receipt = await inbox.accept_inbox_item(session_id=session_id, user_id=user_id, delivery="followup",
                                            prompt=prompt)
    return user_id, session_id, receipt


async def test_a_second_hold_check_keeps_inbox_input_accepted(own_database, fake_drive):
    from agent import inbox
    user_id, session_id, receipt = await _accepted()
    check = _InboxHold(held_at_claim={session_id})
    with ext.use(_holding(check)):
        assert await inbox.wake_inbox_session(session_id, user_id) is None
        await inbox.quiesce_inbox_tasks(timeout=5)
    assert fake_drive == [] and ext.HoldPoint.INPUT_CLAIM in check.points
    assert (await inbox.get_inbox_item(receipt.id, user_id=user_id)).state == "accepted"


async def test_a_hold_refusing_the_reservation_leaves_the_input_and_recovery_goes_on(own_database, fake_drive):
    from agent import inbox
    held_user, held_session, held_receipt = await _accepted("held")
    broken_user, broken_session, _broken_receipt = await _accepted("broken")
    free_user, free_session, free_receipt = await _accepted("free")
    check = _InboxHold(refuse_reserve={held_session: _Held("paused elsewhere"),
                                       broken_session: RuntimeError("hold check bug")})
    with ext.use(_holding(check)):
        assert await inbox.wake_inbox_session(held_session, held_user) is None
        resumed = await inbox.resume_claimable_inbox_sessions()
        await inbox.quiesce_inbox_tasks(timeout=5)
    # The held session and the failing one are skipped; every other session still wakes.
    assert free_session in resumed and held_session not in resumed and broken_session not in resumed
    assert fake_drive == [free_session]
    assert (await inbox.get_inbox_item(held_receipt.id, user_id=held_user)).state == "accepted"
    assert (await inbox.get_inbox_item(free_receipt.id, user_id=free_user)).state == "settled"


async def test_a_second_hold_check_stops_attachment_delivery(own_database, monkeypatch):
    from agent import inbox
    from agent.driver import reserve_run
    user_id, session_id, _receipt = await _accepted()
    check = _InboxHold(refuse_delivery=_Held("paused before delivery"))
    with ext.use(_holding(check)):
        lease = await reserve_run(session_id, user_id)
        try:
            with pytest.raises(_Held):
                await inbox.deliver_claimed_attachments(lease)
        finally:
            await lease.release(session_status="idle")
    assert check.points[-1] is ext.HoldPoint.ATTACHMENTS


async def test_a_hold_raised_while_delivering_an_item_is_not_a_delivery_failure(own_database, monkeypatch):
    from agent import inbox
    from agent.driver import reserve_run
    user_id, session_id, _receipt = await _accepted()
    recorded = []

    async def claimed_items(lease, *, item_ids):
        return (inbox._ClaimedDeliveryItem(id="item-1", attachments=("asset-1",), origin_ref={},
                                           delivery_attempts=0, delivery_last_error=None),)

    async def deliver(*_args, **_kwargs):
        raise _Held("paused while delivering")

    async def record_failure(lease, *, item_id, error):
        recorded.append(item_id)
        return 1, False

    monkeypatch.setattr(inbox, "_claimed_delivery_items", claimed_items)
    monkeypatch.setattr("sandbox.assets.deliver_asset_ids", deliver)
    monkeypatch.setattr(inbox, "_record_delivery_failure", record_failure)
    with ext.use(_holding(_InboxHold())):
        lease = await reserve_run(session_id, user_id)
        try:
            with pytest.raises(_Held):
                await inbox._deliver_claimed_attachments(lease)
        finally:
            await lease.release(session_status="idle")
    assert recorded == []


# ---------------------------------------------------------------------------
# Item 5: a failing transient-output declaration fails closed only for its own tools
# ---------------------------------------------------------------------------


class _FailingReads:
    name = "probe.reads"
    tool_ids = frozenset({"probe_read"})

    def operation(self, tool, part):
        raise ImportError("the declaration's module is broken")

    def guard(self, part, *, verified):
        return part


def _reads(*declarations):
    def register(registry):
        for declaration in declarations:
            registry.add_transient_output(declaration)
    return ext.KernelExtensions().add(_Plugin("probe.transient", register))


def test_a_failing_declaration_redacts_only_the_tools_it_covers():
    from session.agent_event_log import strip_memory_text
    shell = {"type": "tool", "tool": "bash", "output": "ls output", "metadata": {}}
    probe = {"type": "tool", "tool": "probe_read", "output": "private text", "metadata": {}}
    with ext.use(_reads(_FailingReads())):
        assert ext.transient_operation("bash", shell) is None
        assert strip_memory_text(dict(shell))["output"] == "ls output"
        assert ext.transient_operation("probe_read", probe) == "unknown"
        assert "private text" not in strip_memory_text(dict(probe))["output"]


def test_the_memory_declaration_reads_odd_arguments_as_no_memory_read(caplog):
    from memory.plugin import MemoryTransientReads
    with ext.use(_reads(MemoryTransientReads())):
        odd = {"input": {"action": ["get_user_context"]}}
        assert ext.transient_operation("creator_context", odd) is None
        assert ext.transient_operation("batch", {"input": {"invocations": [
            {"tool": ["memory_search"]}, {"tool": "creator_context", "parameters": {"action": {"a": 1}}},
            "not a call"]}}) is None
        assert ext.transient_operation("creator_context", {"state": {"input": {"action": "search_memories"}}}) \
            == "creator_context"
        assert ext.transient_operation("batch", {"input": {"invocations": [{"tool": "memory_read_sources"}]}}) \
            == "batch"
        assert ext.transient_operation("memory_search", {}) == "memory_search"
    assert "Transient output check failed" not in caplog.text


# ---------------------------------------------------------------------------
# Item 9: a pack that cannot list its tools stops startup; a failing admit withholds what it declares
# ---------------------------------------------------------------------------


class _Pack:
    capability = None

    def __init__(self, name, own=(), *, withholds=(), tools_fail=False, admit_fails=False):
        self.name, self.own, self.tools_fail, self.admit_fails = name, own, tools_fail, admit_fails
        self.withholds = frozenset(withholds)

    def tools(self):
        if self.tools_fail:
            raise ImportError(f"{self.name}: a tool module failed to import")
        from types import SimpleNamespace
        return {tool_id: SimpleNamespace(id=tool_id) for tool_id in self.own}

    def admit(self, tools, *, user_id):
        if self.admit_fails:
            raise RuntimeError("the pack's flags could not be read")
        return tools

    async def before_call(self, tool_id, args, ctx):
        return None


def _packs(*packs):
    def register(registry):
        for pack in packs:
            registry.add_tool_pack(pack)
    return ext.KernelExtensions().add(_Plugin("probe.packs", register))


def test_a_pack_that_cannot_list_its_tools_stops_registering_the_built_ins(monkeypatch):
    from tool import registry as tool_registry
    monkeypatch.setattr(tool_registry, "_tools", {})
    with ext.use(_packs(_Pack("fine", ("fine_tool",)), _Pack("broken", tools_fail=True))):
        with pytest.raises(ImportError, match="broken"):
            tool_registry.register_builtin_tools(load_custom=False)


def test_a_failing_admit_withholds_its_own_tools_and_the_ids_it_declares():
    pack = _Pack("probe", ("own_tool",), withholds={"assistant_alias"}, admit_fails=True)
    with ext.use(_packs(pack)):
        admitted = ext.admit_pack_tools({"own_tool": 1, "assistant_alias": 2, "other": 3}, user_id="u")
    assert admitted == {"other": 3}


def test_a_failing_memory_admit_withholds_the_assistants_memory_reads(monkeypatch):
    import kernel_plugins

    def unreadable():
        raise RuntimeError("configuration unreadable")

    tools = {"memory.read_more": 1, "memory.prepare": 2, "memory_search": 3, "read": 4}
    with ext.use(kernel_plugins.production_extensions()):
        monkeypatch.setattr("core.config.get_config", unreadable)
        admitted = ext.admit_pack_tools(dict(tools), user_id="u")
    assert admitted == {"read": 4}


# ---------------------------------------------------------------------------
# Item 10: each plugin's lifecycle hook is isolated; stop names cannot collide
# ---------------------------------------------------------------------------


class _Lifecycle:
    """A plugin whose lifecycle hooks record themselves, and fail when told to."""

    def __init__(self, name, log, *, fails=(), stops=()):
        self.name, self.log, self.fails = name, log, set(fails)
        self.background_services = frozenset(stops)
        self._stops = tuple(stops)

    def register(self, registry):
        return None

    async def _hook(self, hook):
        self.log.append((hook, self.name))
        if hook in self.fails:
            raise RuntimeError(f"{self.name} {hook} failed")

    async def startup(self, app):
        await self._hook("startup")

    async def start_background(self, app):
        await self._hook("start_background")

    def stop_background(self, app):
        if "stop_background" in self.fails:
            raise RuntimeError(f"{self.name} cannot list its stops")
        return {name: f"{self.name}:{name}" for name in self._stops}

    async def shutdown(self, app):
        await self._hook("shutdown")


async def test_one_plugins_failing_lifecycle_hook_does_not_skip_the_others():
    log = []
    # Registered like trajectory (first) and memory.cleanup (after it): shutdown runs in reverse.
    registry = ext.KernelExtensions().add(_Lifecycle("spool", log)).add(
        _Lifecycle("pool", log, fails={"startup", "start_background", "shutdown"}))
    await registry.startup(None)
    await registry.start_background(None)
    await registry.shutdown(None)
    assert log == [("startup", "spool"), ("startup", "pool"), ("start_background", "spool"),
                   ("start_background", "pool"), ("shutdown", "pool"), ("shutdown", "spool")]


async def test_a_required_plugins_failing_startup_stops_startup():
    """main.py's lifespan awaits ``startup``: a required plugin's failure reaches it and the app does not start."""
    log = []
    registry = ext.KernelExtensions().add(_Lifecycle("pool", log, fails={"startup"}), required=True).add(
        _Lifecycle("spool", log))
    with pytest.raises(RuntimeError, match="pool startup failed"):
        await registry.startup(None)
    assert log == [("startup", "pool")]


def test_prompt_sections_and_recovery_hooks_refuse_a_taken_name():
    from agent.extensions.contracts import RecoveryPhase

    class Section:
        name, order = "probe.section", 0

        def render(self, context):
            return None

    class Hook:
        name = "probe.hook"

        async def recover(self):
            return 0

    registry = ext.KernelExtensions()
    registry.add_prompt_section(Section())
    with pytest.raises(ValueError, match="prompt section 'probe.section' is already registered"):
        registry.add_prompt_section(Section())
    registry.add_recovery_hook(Hook())
    # Recovery reports count by name, so the name is taken in every phase.
    with pytest.raises(ValueError, match="recovery hook 'probe.hook' is already registered"):
        registry.add_recovery_hook(Hook(), phase=RecoveryPhase.BEFORE_DRIVER)


def test_every_registry_slot_names_the_interface_its_registrations_are_checked_against():
    from agent.extensions import registry as module
    from agent.extensions.validation import _INTERFACES

    slots = [name for name in ext.KernelExtensions.__dataclass_fields__ if name not in module._NOT_SLOTS]
    unknown = [slot for slot in slots if module._slot_interface(slot) not in (*_INTERFACES, None)]
    assert unknown == []


def test_background_stops_survive_a_failing_plugin_and_never_replace_another():
    log = []
    registry = ext.KernelExtensions().add(_Lifecycle("broken", log, fails={"stop_background"}, stops=("a",))).add(
        _Lifecycle("worker", log, stops=("push", "worker_queue")))
    stops = registry.stop_background(None, reserved=frozenset({"push"}))
    # The entry point's own "push" keeps its name; the plugin's stop still runs, renamed.
    assert stops == {"worker.push": "worker:push", "worker_queue": "worker:worker_queue"}


def test_a_plugin_stop_needs_declared_names():
    class Undeclared:
        name = "probe.undeclared"

        def register(self, registry):
            return None

        def stop_background(self, app):
            return {}
    with pytest.raises(TypeError, match="defines stop_background without background_services"):
        ext.KernelExtensions().add(Undeclared())


def test_the_entry_point_refuses_a_plugin_stop_named_like_its_own_service(monkeypatch):
    import kernel_plugins
    import main
    production = kernel_plugins.production_extensions

    def with_a_push_worker():
        return production().add(_Lifecycle("probe.push", [], stops=("push",)))

    monkeypatch.setattr(kernel_plugins, "production_extensions", with_a_push_worker)
    with pytest.raises(RuntimeError, match="push"):
        main._build_kernel_extensions(None)


def test_the_entry_points_own_service_names_are_the_ones_it_stops():
    import ast
    import inspect
    import main
    stopped = next(node for node in ast.walk(ast.parse(inspect.getsource(main.lifespan)))
                   if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "own_services")
    assert {keyword.arg for keyword in stopped.value.keywords} == main._BACKGROUND_SERVICES


# ---------------------------------------------------------------------------
# Item 11: plugin recovery runs before the external-effect scan
# ---------------------------------------------------------------------------


async def test_plugin_recovery_runs_before_the_external_effect_scan(monkeypatch):
    from agent import recovery_service
    from agent.effect_ledger import EffectRecoveryResult
    calls = []

    def phase(name, result):
        async def run(*_args, **_kwargs):
            calls.append(name)
            return result
        return run

    for target, name, result in (
            ("agent.driver.recover_expired_driver_records", "drivers", []),
            ("agent.task_handoff.recover_task_handoff_outboxes", "outboxes", 0),
            ("agent.recovery.reconcile_completed_task_handoffs", "rejoin", []),
            ("agent.recovery.repair_expired_sessions", "repair", []),
            ("agent.recovery.resume_reserved_prompts", "resume", ([], [])),
            ("agent.recovery.resume_unbound_task_children", "unbound", []),
            ("agent.inbox.settle_orphaned_claims", "inbox_settle", 0),
            ("agent.inbox.resume_claimable_inbox_sessions", "inbox_resume", []),
            ("agent.effect_ledger.recover_external_effects_once", "effects", EffectRecoveryResult())):
        monkeypatch.setattr(target, phase(name, result))

    class Receipts:
        name = "probe.receipts"

        async def recover(self):
            calls.append("plugin")
            return 2

    def register(registry):
        registry.add_recovery_hook(Receipts())
    with ext.use(ext.KernelExtensions().add(_Plugin("probe.recovery", register))):
        result = await recovery_service.recover_agent_work_once()
    assert calls[-3:] == ["inbox_resume", "plugin", "effects"]
    assert result.plugin_recovered == 2


# ---------------------------------------------------------------------------
# Item 12: question.ask accepts the kernel's kinds and registered ones only
# ---------------------------------------------------------------------------


class _ProbeCard:
    kind = "probe_card"
    tools = frozenset({"probe_tool"})

    def asked(self, session):
        return {"asked_in": session.workspace_id}

    async def apply_locked(self, db, session, row, answer):
        return {"title": "probe", "output": "applied", "metadata": answer.metadata}, []


async def test_a_registered_kind_can_be_asked_from_the_tools_its_handler_names(state):
    from db.models.question import QuestionCheckpoint
    from tests.unit.test_durable_questions import checkpoint, read

    def register(registry):
        registry.add_question_continuation(_ProbeCard())
    with ext.use(ext.KernelExtensions().add(_Plugin("probe.cards", register))):
        request_id = await checkpoint(tool="probe_tool", continuation={"kind": "probe_card", "ref": "r1"})
    row = await read(QuestionCheckpoint, request_id)
    assert row.continuation == {"kind": "probe_card", "ref": "r1", "asked_in": "w1"}


async def test_a_kind_no_handler_applies_is_refused_when_it_is_asked(state):
    from question import question as q
    from tests.unit.test_durable_questions import checkpoint
    # The assistant (plan_exit) and the memory feature (memory_proposal) are left out.
    with ext.use(ext.KernelExtensions()):
        with pytest.raises(ValueError, match="Unsupported question continuation"):
            await checkpoint(tool="plan_exit", continuation={"kind": "plan_exit"})
        with pytest.raises(ValueError, match="Unsupported question continuation"):
            await checkpoint(part_id="p2", tool="memory.remember",
                             continuation={"kind": "memory_proposal", "memory_id": "m1"})
        assert await q.list_pending("u1") == []


async def test_the_memory_cards_still_save_their_workspace(state):
    from db.models.question import QuestionCheckpoint
    from tests.unit.test_durable_questions import checkpoint, read
    request_id = await checkpoint(tool="memory_forget", continuation={"kind": "memory_forget", "memory_id": "m1"})
    assert (await read(QuestionCheckpoint, request_id)).continuation == {
        "kind": "memory_forget", "memory_id": "m1", "workspace_id": "w1"}


# ---------------------------------------------------------------------------
# Item 13: the turn budget is the session kind's own
# ---------------------------------------------------------------------------


class _ProbeBudget:
    turn_id = "probe-turn"
    mode = "ordinary"
    error = None
    limits = {"model_requests": 20, "tool_calls": 20, "wall_time_seconds": 60}
    slowest_step_seconds = 0

    def __init__(self, log):
        self.log = log

    def check(self):
        self.log.append("check")

    async def admit(self, kind, identity):
        self.log.append(("admit", kind))

    def needs_reply(self, step):
        return False

    async def reconcile_error(self):
        return None

    async def close(self):
        self.log.append("close")


def _budgeted_kind(log, *, opens=True):
    class Budgeted(ext.PlainSessionKind):
        kind = "probe_budgeted"
        turn_budget = True

        if opens:
            async def open_turn_budget(self, lease):
                log.append(("open", lease.session_id))
                return _ProbeBudget(log)
    return Budgeted()


def test_a_kind_with_a_turn_budget_must_open_it_itself():
    with pytest.raises(TypeError, match="sets turn_budget without its own open_turn_budget"):
        ext.KernelExtensions().add_session_kind(_budgeted_kind([], opens=False))


async def test_another_session_kind_runs_its_turns_with_its_own_budget(state, loop_harness, monkeypatch):
    import litellm
    from unittest.mock import AsyncMock
    from litellm.types.utils import Delta, ModelResponseStream, StreamingChoices
    from sqlalchemy import update
    import db.base as database
    from agent import llm
    from db.models.session import Session
    from session.session import create_user_message, get_messages

    async def completion(**_kwargs):
        async def chunks():
            yield ModelResponseStream(choices=[StreamingChoices(index=0, finish_reason=None,
                                                                delta=Delta(content="done"))])
            yield ModelResponseStream(choices=[StreamingChoices(index=0, finish_reason="stop", delta=Delta())])
        return chunks()

    monkeypatch.setattr(litellm, "acompletion", completion)
    monkeypatch.setattr(llm, "provider_kwargs", lambda _model: {})
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock(return_value=[]))
    async with database.get_db_session() as db:
        await db.execute(update(Session).where(Session.id == "s1").values(kind="probe_budgeted",
                                                                          model="openai/gpt-4o"))
    log = []
    registry = ext.KernelExtensions().add(_Plugin("probe.kind", lambda r: r.add_session_kind(_budgeted_kind(log))))
    await create_user_message("s1", "hello", model="openai/gpt-4o", user_id="u1")
    with ext.use(registry):
        await loop_harness.loop.run_loop("s1", user_id="u1")
    replies = [message for message in await get_messages("s1", user_id="u1") if message.role == "assistant"]
    # The assistant's budget no longer refuses the turn as foreign input (ASSISTANT_INPUT_REQUIRED);
    # the kind's own budget ran it.
    assert replies and [message.error for message in replies if message.error] == []
    assert log[0] == ("open", "s1") and "close" in log
