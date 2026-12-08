"""Billing as a kernel plugin (4bb0d546:docs/kernel-refactor/billing-plugin.md).

The kernel no longer imports ``billing``; ``billing/plugin.py`` registers the
model meter and the plan confirmation gate. These tests pin that admission,
metering, settlement and the plan gate happen exactly where and in the order
they did when ``agent/llm.py`` and ``question/question.py`` called billing
themselves, in every ``BILLING_MODE`` (enforce, shadow, off) and with the
plugin left out, against the real ledger on the test database.
"""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select

import agent.extensions as ext
from billing.plugin import BillingPlugin, CreditMeter, PlanConfirmationGate
from billing.service import BillingError, UsageMeter, lock_balance
from core.identifier import ascending
from db.base import get_db_session
from db.models.billing import CreditBalance, CreditLedger, UsageEvent
from db.repository.user_repo import PgUserRepo
from billing.pricing import normalize_usage, quote
from session.session import create_session
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)
from tests.unit.test_model_adapter_wire import USAGE, _Stream, _text_reply
from tool.tool import ToolContext

MODEL = "openai/qwen3.8-flash"  # priced, and served by the LiteLLM channel


# -- Registration --------------------------------------------------------------

async def test_api_key_conversations_keep_the_partner_route(monkeypatch):
    from agent.extensions import ChatStep
    from agent.model.profile import _get_variant_kwargs, model_profile
    from billing.partner import route_reasoning
    from billing.plugin import PartnerChatRouter
    from core.config import PRODUCT_CHAT_MODEL, load_config

    monkeypatch.setenv("OPENBOX_MODEL", "openai/qwen3.8-max")
    monkeypatch.setenv("OPENBOX_PRODUCT_CHAT_TIERS", "false")
    config = load_config()
    monkeypatch.setattr("core.config.get_config", lambda: config)
    router = PartnerChatRouter()
    consumer = SimpleNamespace(id="s1", parent_id=None, api_key_id=None, model=PRODUCT_CHAT_MODEL, variant=None)
    assert await router.route(consumer) is None
    partner = SimpleNamespace(id="s2", parent_id=None, api_key_id="key", model="openai/qwen3.8-max", variant=None)
    route = await router.route(partner)
    assert route.model_id == "openai/qwen3.8-max"
    assert route.step(SimpleNamespace(model=None, variant="low")) == ChatStep("openai/qwen3.8-max", "low")
    # On the product model the partner contract offers low to xhigh, xhigh by default;
    # consumer chat stays pinned to the product effort.
    reasoning = route_reasoning(PRODUCT_CHAT_MODEL)
    assert route_reasoning("openai/qwen3.8-max") is None
    assert _get_variant_kwargs(PRODUCT_CHAT_MODEL, None, False, reasoning) == {"reasoning_effort": "xhigh"}
    assert _get_variant_kwargs(PRODUCT_CHAT_MODEL, "high", False, reasoning) == {"reasoning_effort": "high"}
    assert _get_variant_kwargs(PRODUCT_CHAT_MODEL, "high") == {"reasoning_effort": "medium"}
    # The partner's efforts are the ones the product model's profile lists, unpinned.
    own = model_profile(PRODUCT_CHAT_MODEL).reasoning
    assert own.pinned and own.variants == ("medium",)
    assert (reasoning.variants, reasoning.wire, reasoning.pinned) == (tuple(own.wire), own.wire, False)


def test_a_step_route_reasoning_reaches_only_the_step_model(monkeypatch):
    """A tool's call to another model from a partner step keeps that model's own reasoning."""
    from agent.extensions import ChatStep
    from agent.model import llm
    from billing.partner import route_reasoning
    from core.config import PRODUCT_CHAT_MODEL

    monkeypatch.setattr(llm, "provider_kwargs", lambda _model: {})
    ctx = ToolContext(chat_step=ChatStep(PRODUCT_CHAT_MODEL, None, route_reasoning(PRODUCT_CHAT_MODEL)))

    def sent(model_id):
        return llm._model_request(model_id, [], [], {}, variant=None, tool_choice=None, trace_ctx=ctx,
                                  purpose="chat", cache_key="", max_output_tokens=None).variant_kwargs

    assert sent(PRODUCT_CHAT_MODEL) == {"reasoning_effort": "xhigh"}
    assert sent("deepseek/deepseek-v4-flash") == {"thinking": {"type": "enabled"}, "reasoning_effort": "high"}


def _billing_shape(registry):
    return ([plugin.name for plugin in registry.plugins if plugin.name == "billing"],
            type(registry.model_meter).__name__, getattr(registry.model_meter, "name", None),
            [gate.name for gate in registry.answer_gates], getattr(registry.chat_router, "name", None))


def test_the_entry_point_the_tests_and_the_eval_register_billing_alike(kernel_extensions):
    import main
    from tests.manual.agent_behavior_eval import eval_extensions

    production = main._build_kernel_extensions(None)
    expected = (["billing"], "CreditMeter", "billing.usage_meter", ["billing.plan_quote"], "billing.partner_chat")
    assert _billing_shape(production) == expected
    assert _billing_shape(kernel_extensions) == expected
    assert _billing_shape(eval_extensions()) == expected
    assert [plugin.name for plugin in kernel_extensions.plugins] == [plugin.name for plugin in production.plugins]
    # Registered before the sandbox and the scheduler, so its deployment checks
    # run before anything schedules work (tests/unit/test_startup_order.py), and
    # after memory, whose recovery hook keeps running first. It adds no tool
    # stage, prompt section or tool, so nothing else's order changes.
    names = [plugin.name for plugin in production.plugins]
    assert names.index("memory") < names.index("billing") < names.index("sandbox") < names.index("cron")
    alone = ext.KernelExtensions().add(BillingPlugin())
    assert (alone.prompt_sections, alone.tool_packs, alone.tool_catalogs) == ((), (), ())
    assert (alone.tool_guards, alone.tool_admissions, alone.tool_wrappers) == ((), (), ())


def test_one_model_meter_and_unique_answer_gates():
    registry = ext.KernelExtensions()
    registry.set_model_meter(CreditMeter())
    with pytest.raises(ValueError, match="one model meter"):
        registry.set_model_meter(CreditMeter())
    registry.add_answer_gate(PlanConfirmationGate())
    with pytest.raises(ValueError, match="already registered"):
        registry.add_answer_gate(PlanConfirmationGate())
    registry.seal()
    with pytest.raises(RuntimeError):
        ext.KernelExtensions(_sealed=True).set_model_meter(CreditMeter())


def test_the_price_step_comes_from_the_plugin():
    from agent.context.budget import stage_summary_threshold
    from billing.pricing import long_context_cutoff

    assert long_context_cutoff("openai/gpt-6.2-sol") == 272_000
    with ext.use(ext.KernelExtensions().add(BillingPlugin())):
        assert stage_summary_threshold("openai/gpt-6.2-sol") == 250_000
        assert stage_summary_threshold("test/unpriced") is None
    with ext.use(ext.KernelExtensions()):
        assert stage_summary_threshold("openai/gpt-6.2-sol") is None


def test_the_kernel_owns_the_usage_normaliser():
    import billing.pricing
    from agent.model import llm
    from agent.model.usage import normalize_usage

    assert billing.pricing.normalize_usage is normalize_usage
    assert llm._normalize_usage(SimpleNamespace(prompt_tokens=600, completion_tokens=50)) == {
        "input": 600, "output": 50, "total": 650, "cache": 0,
        "cache_write_1h": 0, "cache_read_explicit": 0}


# -- The model call facade ------------------------------------------------------

class _Call:
    context = None

    def __init__(self):
        self.finished = False

    async def stream_chunks(self, stream, block_builder):
        async for chunk in stream:
            yield chunk

    async def chunk(self, raw, *, blocks=None):
        return None

    async def capture_usage(self, usage):
        return None

    async def finish(self, status, *, reason=None, error=None):
        self.finished = True


class _Wrapper(ext._NullCallWrapper):
    """The call wrapper's view of a model call, in order."""

    def __init__(self, log):
        self.log = log

    async def begin_model_call(self, ctx, *, purpose, model_id, payload, capture_level):
        self.log.append(("begin_model_call", purpose))
        return _Call()

    def bind_model_billing(self, ctx, meter):
        self.log.append(("bind_model_billing", meter is not None))

    async def capture_billing(self, context, meter, usage, credits, purpose):
        self.log.append(("capture_billing", meter is not None, usage, None if credits is None else str(credits),
                         purpose))


def _registry(log, *, billing=True):
    """The traced call wrapper and the assistant's Task hold check (the run check before the meter)."""
    from assistant.plugin import TaskHoldCheck
    registry = ext.KernelExtensions()
    registry.set_call_wrapper(_Wrapper(log))
    registry.add_hold_check(TaskHoldCheck())
    if billing:
        registry.add(BillingPlugin())
    return registry


@pytest.fixture
async def account(monkeypatch):
    """A user, a session on MODEL, and an empty balance without period allowances (as test_billing.py)."""
    from unittest.mock import AsyncMock
    monkeypatch.setattr("billing.subscriptions.ensure_period_allowance", AsyncMock())
    user = await PgUserRepo().create(id=ascending("test_user"), username="metering_" + uuid4().hex,
                                     email=uuid4().hex + "@example.test", password_hash="unused")
    session = await create_session(user_id=user["id"], title="Metering test", model=MODEL)
    return SimpleNamespace(user=user, session=session, workspace_id=session.workspace_id)


async def _set_balance(workspace_id: str, amount: str) -> None:
    async with get_db_session() as db:
        (await lock_balance(db, workspace_id)).balance = Decimal(amount)


async def _balance(workspace_id: str) -> Decimal:
    async with get_db_session() as db:
        return (await db.get(CreditBalance, (workspace_id, "video"))).balance


async def _events_for(message_id: str) -> list[UsageEvent]:
    async with get_db_session() as db:
        return list((await db.scalars(select(UsageEvent).where(UsageEvent.message_id == message_id))).all())


@pytest.fixture
def traced(monkeypatch):
    """One log of the run checks, the meter, the call wrapper and the provider, in call order."""
    import litellm
    from agent.model import llm

    log: list = []

    async def assert_current(phase):
        log.append(("run_current", phase))

    async def require_runnable(session_id, user_id, *, abort=None):
        log.append(("task_hold",))

    start, finish = UsageMeter.start, UsageMeter.finish

    async def metered_start(**kwargs):
        log.append(("meter_start", kwargs))
        return await start(**kwargs)

    async def metered_finish(self, usage):
        log.append(("meter_finish", usage))
        return await finish(self, usage)

    async def acompletion(**kwargs):
        log.append(("provider", kwargs["model"], kwargs.get("stream", False)))
        if kwargs.get("stream"):
            return _Stream(_text_reply(reasoning=False))
        return SimpleNamespace(usage=dict(USAGE), choices=[SimpleNamespace(
            index=0, finish_reason="stop", message=SimpleNamespace(content="A title"))])

    monkeypatch.setattr("question.runtime.assert_current", assert_current)
    monkeypatch.setattr("assistant.scheduling.require_runnable", require_runnable)
    monkeypatch.setattr(UsageMeter, "start", metered_start)
    monkeypatch.setattr(UsageMeter, "finish", metered_finish)
    for setting in ("modify_params", "drop_params", "reasoning_auto_summary"):
        monkeypatch.setattr(litellm, setting, getattr(litellm, setting))
    monkeypatch.setattr(litellm, "acompletion", acompletion)
    monkeypatch.setattr(llm, "provider_kwargs", lambda _model: {})
    return log


def _credits(usage: dict) -> str:
    """What the meter charges for ``usage`` now, as the finish event and the capture carry it."""
    return str(quote(MODEL, normalize_usage(usage)).credits)


NORMALIZED = {"input": 100, "output": 20, "total": 120, "cache": 0,
              "cache_write_1h": 0, "cache_read_explicit": 0}


def _meter_start(account, message_id, kind="chat"):
    return ("meter_start", {"model_id": MODEL, "session_id": account.session.id, "user_id": account.user["id"],
                            "message_id": message_id, "kind": kind})


async def _stream(account, log, message_id) -> list[dict]:
    from agent.model import llm
    ctx = ToolContext(session_id=account.session.id, user_id=account.user["id"], message_id=message_id)
    events = []
    async for event in llm.stream_llm(None, ["System"], [{"role": "user", "content": "hi"}], {}, MODEL, ctx):
        log.append(("event", event["type"]))
        events.append(event)
    return events


# (BILLING_MODE, balance, the settled status, charged to the balance)
METERED = [("enforce", "5", "charged"), ("shadow", "0", "shadow")]


@pytest.mark.parametrize(("mode", "balance", "status"), METERED)
async def test_a_metered_stream_is_admitted_metered_and_settled_in_the_original_order(
        mode, balance, status, account, traced, monkeypatch):
    monkeypatch.setenv("BILLING_MODE", mode)
    await _set_balance(account.workspace_id, balance)
    message_id = "m-" + uuid4().hex
    with ext.use(_registry(traced)):
        events = await _stream(account, traced, message_id)
    [event] = await _events_for(message_id)
    credits = _credits(NORMALIZED)
    assert event.credits == Decimal(credits)
    assert traced == [
        ("run_current", "request"), ("task_hold",),            # the run checks first: a held task opens no meter
        _meter_start(account, message_id),                     # admission and the meter, one step
        ("bind_model_billing", True),
        ("begin_model_call", "chat"), ("task_hold",),          # the adapter re-checks after the wrapper saw it
        ("provider", MODEL, True),
        ("event", "text_delta"), ("event", "text_delta"),   # usage events are folded, not delivered
        ("meter_finish", NORMALIZED),                          # settled before the finish event is delivered
        ("capture_billing", True, NORMALIZED, credits, "chat"),
        ("event", "finish"),
    ]
    assert events[-1]["usage"] == {**NORMALIZED, "cost": 0.0, "credits": None}
    assert event.status == status and event.total_tokens == 120 and event.kind == "chat"
    assert await _balance(account.workspace_id) == Decimal(balance)
    async with get_db_session() as db:
        ledger = await db.scalar(select(func.count()).select_from(CreditLedger)
                                 .where(CreditLedger.reference_id == event.id))
    assert ledger == 0


async def test_billing_off_and_no_plugin_send_the_same_unmetered_stream(account, traced, monkeypatch):
    monkeypatch.setenv("BILLING_MODE", "off")
    message_id = "m-" + uuid4().hex
    with ext.use(_registry(traced)):
        off = await _stream(account, traced, message_id)
    off_log = list(traced)
    traced.clear()
    monkeypatch.setenv("BILLING_MODE", "enforce")  # without the plugin nothing reads it
    with ext.use(_registry(traced, billing=False)):
        bare = await _stream(account, traced, message_id)
    unmetered = [("run_current", "request"), ("task_hold",), ("bind_model_billing", False),
                 ("begin_model_call", "chat"), ("task_hold",), ("provider", MODEL, True),
                 ("event", "text_delta"), ("event", "text_delta"), ("event", "finish")]
    # Off: billing is asked (and declines) exactly where it was; no plugin: nobody is asked.
    assert off_log == unmetered[:2] + [_meter_start(account, message_id)] + unmetered[2:]
    assert traced == unmetered
    assert off[-1]["usage"] == NORMALIZED and "credits" not in off[-1]["usage"]
    assert [_plain(e) for e in off] == [_plain(e) for e in bare]
    assert await _events_for(message_id) == []


def _plain(event):
    return {key: value for key, value in event.items() if key != "error"}


async def test_exhausted_quota_refuses_the_call_before_anything_is_sent(account, traced, monkeypatch):
    from unittest.mock import AsyncMock
    from billing.gpt_quota import GPTQuota
    monkeypatch.setattr("billing.gpt_quota.quota_for_workspace", AsyncMock(return_value=GPTQuota(Decimal(0))))
    monkeypatch.setenv("BILLING_MODE", "enforce")
    message_id = "m-" + uuid4().hex
    with ext.use(_registry(traced)):
        with pytest.raises(BillingError) as refused:
            await _stream(account, traced, message_id)
    assert refused.value.code == "GPT_QUOTA_EXHAUSTED"
    assert traced == [("run_current", "request"), ("task_hold",), _meter_start(account, message_id)]
    assert await _events_for(message_id) == []


async def test_a_held_task_opens_no_meter(account, traced, monkeypatch):
    from agent.model import llm
    from assistant.scheduling import TaskSchedulingHeld

    monkeypatch.setenv("BILLING_MODE", "shadow")

    async def held(session_id, user_id, *, abort=None):
        traced.append(("task_hold",))
        raise TaskSchedulingHeld({"reason": "test"})
    monkeypatch.setattr("assistant.scheduling.require_runnable", held)
    ctx = ToolContext(session_id=account.session.id, user_id=account.user["id"], message_id="m-held")
    with ext.use(_registry(traced)):
        with pytest.raises(TaskSchedulingHeld):
            async for _ in llm.stream_llm(None, [], [], {}, MODEL, ctx):
                pass
        with pytest.raises(TaskSchedulingHeld):
            await llm.complete(MODEL, ctx, [], billing_kind="title")
    assert traced == [("run_current", "request"), ("task_hold",)] * 2
    assert await _events_for("m-held") == []


@pytest.mark.parametrize(("mode", "balance", "status"), METERED)
async def test_closing_a_stream_settles_the_observed_usage_once_even_when_cancelled(
        mode, balance, status, account, traced, monkeypatch):
    """The consumer's close settles what was observed; cancelling the close does not abandon the charge."""
    from agent.model import llm

    monkeypatch.setenv("BILLING_MODE", mode)
    await _set_balance(account.workspace_id, balance)
    settling, release = asyncio.Event(), asyncio.Event()
    finish = UsageMeter.finish  # the traced one

    async def slow_finish(self, usage):
        settling.set()
        await release.wait()
        return await finish(self, usage)

    async def provider(*args, **kwargs):
        yield {"type": "usage", "usage": {"input": 10, "output": 2}}
        yield {"type": "text_delta", "text": "partial"}
        await asyncio.Event().wait()

    monkeypatch.setattr(UsageMeter, "finish", slow_finish)
    monkeypatch.setattr(llm, "_stream_litellm_direct", provider)
    message_id = "m-" + uuid4().hex
    ctx = ToolContext(session_id=account.session.id, user_id=account.user["id"], message_id=message_id)
    with ext.use(_registry(traced)):
        stream = llm.stream_llm(None, [], [], {}, MODEL, ctx)
        assert (await anext(stream))["type"] == "text_delta"
        closing = asyncio.create_task(stream.aclose())
        await settling.wait()
        closing.cancel()
        await asyncio.sleep(0)
        assert not closing.done()  # the shielded settlement is awaited before the cancellation goes on
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await closing
    [event] = await _events_for(message_id)
    assert event.status == status and event.total_tokens == 12
    assert [entry for entry in traced if entry[0] in {"meter_finish", "capture_billing"}] == [
        ("meter_finish", {"input": 10, "output": 2}),
        ("capture_billing", True, {"input": 10, "output": 2}, _credits({"input": 10, "output": 2}), "chat")]
    assert await _balance(account.workspace_id) == Decimal(balance)


@pytest.mark.parametrize(("mode", "balance", "status"), METERED)
async def test_a_completion_is_a_metered_stream_of_its_kind(mode, balance, status, account, traced, monkeypatch):
    """``complete`` reads one ``stream_llm`` reply: admitted, metered and settled as a stream is."""
    from agent.model import llm

    monkeypatch.setenv("BILLING_MODE", mode)
    await _set_balance(account.workspace_id, balance)
    message_id = "m-" + uuid4().hex
    ctx = ToolContext(session_id=account.session.id, user_id=account.user["id"], message_id=message_id)
    with ext.use(_registry(traced)):
        reply = await llm.complete(MODEL, ctx, [{"role": "user", "content": "hi"}], billing_kind="title")
    assert (reply.text, reply.finish_reason) == ("Hello world", "stop")
    [event] = await _events_for(message_id)
    assert traced == [
        ("run_current", "request"), ("task_hold",), _meter_start(account, message_id, "title"),
        ("bind_model_billing", True), ("begin_model_call", "title"), ("task_hold",),
        ("provider", MODEL, True), ("meter_finish", NORMALIZED),
        ("capture_billing", True, NORMALIZED, _credits(NORMALIZED), "title"),
    ]
    assert event.status == status and event.kind == "title"
    assert await _balance(account.workspace_id) == Decimal(balance)


@pytest.mark.parametrize("mode", ["enforce", "shadow"])
async def test_a_failed_completion_is_settled_as_unreported(mode, account, traced, monkeypatch):
    import litellm
    from agent.model import llm

    monkeypatch.setenv("BILLING_MODE", mode)
    await _set_balance(account.workspace_id, "5")

    async def fail(**kwargs):
        traced.append(("provider", kwargs["model"], kwargs.get("stream", False)))
        raise RuntimeError("provider down")
    monkeypatch.setattr(litellm, "acompletion", fail)
    message_id = "m-" + uuid4().hex
    ctx = ToolContext(session_id=account.session.id, user_id=account.user["id"], message_id=message_id)
    with ext.use(_registry(traced)):
        with pytest.raises(RuntimeError, match="provider down"):
            await llm.complete(MODEL, ctx, [], billing_kind="title")
    [event] = await _events_for(message_id)
    assert event.status == "unreported" and event.credits is None
    assert traced[-2:] == [("meter_finish", None), ("capture_billing", True, None, None, "title")]
    assert await _balance(account.workspace_id) == Decimal("5")


async def test_a_completion_priced_elsewhere_opens_and_settles_nothing(account, traced, monkeypatch):
    """``metered=False`` (footage minutes, Light productions): the run checks run, no meter opens."""
    from agent.model import llm

    monkeypatch.setenv("BILLING_MODE", "enforce")
    message_id = "m-" + uuid4().hex
    ctx = ToolContext(session_id=account.session.id, user_id=account.user["id"], message_id=message_id)
    with ext.use(_registry(traced)):
        reply = await llm.complete(MODEL, ctx, [], billing_kind="footage_analyze", metered=False)
    assert reply.text == "Hello world"
    assert traced == [("run_current", "request"), ("task_hold",), ("begin_model_call", "footage_analyze"),
                      ("task_hold",), ("provider", MODEL, True)]
    assert await _events_for(message_id) == []


# -- The plan confirmation gate ---------------------------------------------------

def _plan_card():
    from question import question as q
    return [q.Question(header="分镜与报价", question="共 2 镜，预估 27 积分，可以开始生成吗？", kind="plan_confirm",
                       options=[q.QuestionOption(label="可以", estimated_credits="27"),
                                q.QuestionOption(label="修改拆段或 prompt")])]


async def _with_plan(total: str = "27") -> None:
    from db.models.session import Session
    async with get_db_session() as db:
        (await db.get(Session, "s1")).plan_quote = {"total": total, "credits_per_cny": "300",
                                                    "items": [{"shot": 1}, {"shot": 2}]}


async def _plan() -> dict:
    from db.models.session import Session
    async with get_db_session() as db:
        return (await db.get(Session, "s1")).plan_quote


async def test_the_plan_gate_runs_before_the_assistant_sees_the_answer(state, monkeypatch):
    from question import question as q
    from tests.unit.test_durable_questions import checkpoint

    order = []

    async def gate(session_id, questions, answers):
        order.append(("gate", session_id, answers))
        raise RuntimeError("plan cannot be paid for")

    async def maybe_reply(row, **kwargs):
        order.append(("maybe_reply",))
        return None
    monkeypatch.setattr("billing.plan_quote.gate_answer", gate)
    monkeypatch.setattr("assistant.requests.maybe_reply", maybe_reply)
    await _with_plan()
    request_id = await checkpoint(questions=_plan_card())
    with pytest.raises(RuntimeError, match="plan cannot be paid for"):
        await q.reply(request_id, [["可以"]], "u1")
    assert order == [("gate", "s1", [["可以"]])]
    # A dismissal is never gated.
    await q.reject(request_id, "u1")
    assert order == [("gate", "s1", [["可以"]]), ("maybe_reply",)]


@pytest.mark.parametrize("mode", ["enforce", "shadow", "off"])
async def test_confirming_a_plan_is_gated_and_stamped_in_every_mode(mode, state, monkeypatch):
    from unittest.mock import AsyncMock
    from billing.plan_quote import PlanInsufficientCredits
    from question import question as q
    from tests.unit.test_durable_questions import checkpoint

    monkeypatch.setenv("BILLING_MODE", mode)
    monkeypatch.setattr("billing.subscriptions.ensure_period_allowance", AsyncMock())
    await _with_plan()
    request_id = await checkpoint(questions=_plan_card())
    if mode == "enforce":
        with pytest.raises(PlanInsufficientCredits):
            await q.reply(request_id, [["可以"]], "u1")
        assert "confirmed_at" not in await _plan()
        async with get_db_session() as db:
            (await lock_balance(db, "w1")).balance = Decimal("30")
    result = await q.reply(request_id, [["可以"]], "u1")
    assert result["applied"] is True
    assert (await _plan())["confirmed_at"]


async def test_an_answer_that_commits_to_nothing_is_not_stamped(state, monkeypatch):
    from question import question as q
    from tests.unit.test_durable_questions import checkpoint

    monkeypatch.setenv("BILLING_MODE", "enforce")
    await _with_plan()
    request_id = await checkpoint(questions=_plan_card())
    assert (await q.reply(request_id, [["修改拆段或 prompt"]], "u1"))["applied"] is True
    assert "confirmed_at" not in await _plan()


async def test_without_the_plugin_a_plan_answer_is_neither_gated_nor_stamped(state, monkeypatch):
    from question import question as q
    from tests.unit.test_durable_questions import checkpoint

    monkeypatch.setenv("BILLING_MODE", "enforce")
    await _with_plan()
    request_id = await checkpoint(questions=_plan_card())
    with ext.use(ext.KernelExtensions()):
        assert (await q.reply(request_id, [["可以"]], "u1"))["applied"] is True
    assert "confirmed_at" not in await _plan()
