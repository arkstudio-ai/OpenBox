"""Credits for media jobs billed by output duration, starting with IMS composition.

LLM calls are metered per token by ``UsageMeter``; a composition is one job
with one price, known up front from duration and output size. Three moments:

- ``quote_compose`` — before anything is submitted: what the cut will cost, so
  the person can be shown the number (the video skill's confirmation card).
- ``precheck_compose`` — in ``enforce`` mode, refuse a submit when the
  workspace has no credits, the same rule ``UsageMeter.start`` applies to LLMs.
- ``settle_compose`` — when IMS reports Success: one ``UsageEvent`` per job
  (idempotent on the job id), posted to the ledger in ``enforce``, recorded
  only in ``shadow``. A failed composition costs nothing, matching IMS.

Prices live in ``rates.json`` under ``media`` so a price change is a data
change with a ``source`` next to it, like every model rate.
"""
from __future__ import annotations

import asyncio
import math
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, AsyncIterator

from billing.denomination import rebase_video_quote, snapshot_ratio, video_quote, video_ratio
from billing.meter import GPT, VIDEO, meter_for_usage
from billing.pricing import PRECISION, catalogue, cost_fx, cost_snapshot
from billing.service import BillingError, billing_mode, lock_balance, post_ledger, require_spendable_balance
from core.log import create_logger

log = create_logger("billing.media")
USAGE_KIND = "video_compose"


def billing_status_lines() -> list[str]:
    """Lines that tell the model whether a ``credits=`` figure was really deducted.

    Outside ``enforce`` the number is a metered estimate; without this the
    model reports "已扣 0.03 积分" while the balance never moves.
    """
    mode = billing_mode()
    if mode == "enforce":
        return ["billing_mode=enforce"]
    return [f"billing_mode={mode}",
            "billing_note=当前为影子计费：credits 只是统计值，积分未实际扣减，向用户汇报时说“统计消耗”，不要说“已扣积分”"]
GENERATION_KIND = "video_generate"
VOICE_KIND = "voice_call"
IMAGE_KIND = "image_gen"
STT_KIND = "video_transcribe"
TRENDS_KIND = "hot_trends"


@dataclass(frozen=True)
class MediaQuote:
    model_id: str            # rates.json media key, e.g. ims-compose-720p
    tier: str                # 720p
    minutes_billed: int
    credits: Decimal | None  # None = no verified price for this output size
    snapshot: dict[str, Any]
    cost: Decimal | None = None  # what it cost us at the recorded basis; None = no basis


def _unit_cost(entry: dict | None, unit: str, quantity: Decimal | int, data: dict, *,
               resolution: str | None = None, seconds: float | None = None) -> tuple[Decimal | None, dict | None]:
    """(cost credits, cost snapshot) for ``quantity`` units of an entry's ``cost`` block.

    Video costs are per resolution and may carry ``duration_bands`` (a vendor
    whose per-second price doubles past 15 s); other media are one price.
    """
    cost = (entry or {}).get("cost")
    if not isinstance(cost, dict):
        return None, None
    price = cost.get(unit)
    rule_id = cost.get("rule_id")
    if unit == "per_second":
        price = (price or {}).get(resolution) if isinstance(price, dict) else None
        rule_id = (cost.get("rule_ids") or {}).get(resolution)
    elif unit == "per_image" and isinstance(price, dict):
        price = price.get(resolution)
        rule_id = (cost.get("rule_ids") or {}).get(resolution)
    if price is None:
        return None, None
    per = Decimal(str(price))
    if not per.is_finite() or per < 0:
        raise ValueError("Invalid media cost")
    multiplier = Decimal(1)
    if seconds is not None:
        for band in cost.get("duration_bands") or []:
            if seconds > int(band["above_seconds"]):
                multiplier = max(multiplier, Decimal(str(band["multiplier"])))
    fx = cost_fx(data, str(cost.get("currency", "CNY")).upper())
    total = (per * multiplier * fx * Decimal(quantity)).quantize(PRECISION)
    extra = {unit: str(per), "multiplier": str(multiplier)} if multiplier != 1 else {unit: str(per)}
    if rule_id:
        extra["rule_id"] = rule_id
    return total, cost_snapshot(cost, extra=extra)


def _with_cost(quote: MediaQuote, cost: Decimal | None, snapshot: dict | None, rule_id: str | None = None) -> MediaQuote:
    extra: dict[str, Any] = {}
    if rule_id:
        extra["rule_id"] = rule_id
    if cost is not None:
        extra["cost"] = snapshot
        extra["cost_credits"] = str(cost)
    if not extra:
        return quote
    return MediaQuote(quote.model_id, quote.tier, quote.minutes_billed, quote.credits, {**quote.snapshot, **extra}, cost)


def compose_tier(width: int, height: int, rates: dict | None = None) -> tuple[str, dict] | None:
    """IMS bills by the output's resolution class; the short side decides it
    (720x1280 vertical is 720P). Returns (media key, rate) or None if unpriced."""
    media = (rates if rates is not None else catalogue()).get("media", {})
    short = min(width, height)
    candidates = [
        (key, rate) for key, rate in media.items()
        if key.startswith("ims-compose-") and isinstance(rate, dict) and short <= int(rate["short_side_max"])
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda kv: int(kv[1]["short_side_max"]))


def quote_compose(width: int, height: int, duration_sec: float | None, *, rates: dict | None = None) -> MediaQuote:
    """Credits for one composition: per second of output at the tier's price, billed in whole minutes.

    IMS charges per output minute (不足 1 分钟按 1 分钟计); the sale price is
    per second but rounds the same way (``min_seconds`` / ``round_seconds``,
    both 60 by default) so a 61-second cut never slips under its two-minute
    cost. A legacy ``per_minute`` entry (an older ``BILLING_RATES_FILE``)
    still bills by the minute.
    """
    data = rates if rates is not None else catalogue()
    picked = compose_tier(width, height, data)
    base = {"version": data["version"], "verified_at": data["verified_at"], "kind": USAGE_KIND}
    if picked is None:
        return MediaQuote("ims-compose", "unpriced", 0, None, {**base, "reason": "No verified price for this output size"})
    key, rate = picked
    tier = key.rsplit("-", 1)[-1]
    if duration_sec is None:
        return MediaQuote(key, tier, 0, None, {**base, "model": key, "reason": "Duration unknown until the shots are trimmed"})
    seconds = math.ceil(float(duration_sec) - 1e-9)
    cost_minutes = max(int((rate.get("cost") or {}).get("min_minutes", 1)), math.ceil(float(duration_sec) / 60 - 1e-9))
    cost, cost_snap = _unit_cost(rate, "per_minute", cost_minutes, data)
    if rate.get("per_second") is not None:
        per_second = Decimal(str(rate["per_second"]))
        if not per_second.is_finite() or per_second < 0:
            raise ValueError("Invalid media rate")
        step = max(1, int(rate.get("round_seconds", 1)))
        billed = max(int(rate.get("min_seconds", 1)), math.ceil(seconds / step) * step)
        credits = (per_second * billed).quantize(PRECISION)
        return video_quote(_with_cost(MediaQuote(key, tier, billed, credits, {
            **base, "model": key, "currency": rate["currency"], "per_second": str(per_second),
            "min_seconds": int(rate.get("min_seconds", 1)), "round_seconds": step,
            "seconds_billed": billed, "duration_sec": float(duration_sec), "source": rate.get("source"),
        }), cost, cost_snap, rate.get("rule_id")), video_ratio(data))
    minutes = max(int(rate.get("min_minutes", 1)), math.ceil(float(duration_sec) / 60 - 1e-9))
    per_minute = Decimal(str(rate["per_minute"]))
    if not per_minute.is_finite() or per_minute < 0:
        raise ValueError("Invalid media rate")
    credits = (per_minute * minutes).quantize(PRECISION)
    return video_quote(_with_cost(MediaQuote(key, tier, minutes, credits, {
        **base, "model": key, "currency": rate["currency"], "per_minute": str(per_minute),
        "min_minutes": int(rate.get("min_minutes", 1)),
        "minutes_billed": minutes, "duration_sec": float(duration_sec), "source": rate.get("source"),
    }), cost, cost_snap, rate.get("rule_id")), video_ratio(data))


def quote_generation(model_id: str, resolution: str | None, duration_sec: float | None,
                     *, rates: dict | None = None) -> MediaQuote:
    """Credits for one generated shot: requested seconds × the model/tier per-second price.

    Billing uses the *requested* duration because that is what the person
    approved on the card and what the gateway charges for; the tool refuses
    smart duration (-1), so it is always explicit.
    """
    data = rates if rates is not None else catalogue()
    base = {"version": data["version"], "verified_at": data["verified_at"], "kind": GENERATION_KIND}
    model = (model_id or "").rsplit("/", 1)[-1]
    key = f"video-gen:{model}:{resolution or '?'}"
    tables = data.get("media", {}).get("video-gen") or {}
    table = tables.get(model)
    if table is None and model == "ComfyUI-MiniMax-H3" and "MiniMax-H3-Max-Turbo" in tables:
        previous = tables["MiniMax-H3-Max-Turbo"]
        table = {k: previous[k] for k in ("per_second", "currency", "verified_at") if k in previous}
        table["source"] = "Existing MiniMax fast tier retail tariff"
    per = None
    if isinstance(table, dict) and resolution:
        per = (table.get("per_second") or {}).get(resolution)
    if per is None:
        return MediaQuote(key, resolution or "unpriced", 0, None,
                          {**base, "model": key, "reason": f"No verified price for {model} at {resolution or 'unknown resolution'}"})
    if duration_sec is None or duration_sec <= 0:
        return MediaQuote(key, resolution, 0, None, {**base, "model": key, "reason": "Duration not explicit (smart duration is not priced)"})
    per_second = Decimal(str(per))
    if not per_second.is_finite() or per_second < 0:
        raise ValueError("Invalid media rate")
    seconds = math.ceil(float(duration_sec) - 1e-9)
    credits = (per_second * seconds).quantize(PRECISION)
    cost, cost_snap = _unit_cost(table, "per_second", seconds, data, resolution=resolution, seconds=seconds)
    return video_quote(_with_cost(MediaQuote(key, resolution, seconds, credits, {
        **base, "model": key, "currency": table["currency"], "per_second": str(per_second),
        "verified_at": table.get("verified_at", base["verified_at"]),
        "seconds_billed": seconds, "duration_sec": float(duration_sec), "source": table.get("source"),
    }), cost, cost_snap, (table.get("rule_ids") or {}).get(resolution)), video_ratio(data))


def quote_image(model_id: str, count: int, *, tier: str | None = None,
                rates: dict | None = None) -> MediaQuote:
    """Credits for generated images: count × the model's per-image price (or the default).

    A model priced by resolution tier (``per_image`` is a ``{tier: price}``
    map, as RunningHub's price-preview reports) needs the request's ``tier``;
    an unlisted tier is unpriced rather than guessed.
    """
    data = rates if rates is not None else catalogue()
    base = {"version": data["version"], "verified_at": data["verified_at"], "kind": IMAGE_KIND}
    model = (model_id or "").rsplit("/", 1)[-1]
    table = data.get("media", {}).get("image-gen") or {}
    rate = table.get(model) or table.get("default")
    key = f"image-gen:{model or 'unknown'}"
    if not isinstance(rate, dict) or count <= 0:
        return MediaQuote(key, "image", 0, None, {**base, "model": key, "reason": "No verified price for this image model"})
    per = rate["per_image"]
    if isinstance(per, dict):
        key = f"{key}:{tier}" if tier else key
        per = per.get(tier or "")
        if per is None:
            return MediaQuote(key, tier or "image", 0, None, {
                **base, "model": key, "reason": f"No verified price for {model} at {tier or 'unknown resolution'}"})
    per_image = Decimal(str(per))
    if not per_image.is_finite() or per_image < 0:
        raise ValueError("Invalid media rate")
    credits = (per_image * int(count)).quantize(PRECISION)
    cost, cost_snap = _unit_cost(rate, "per_image", int(count), data, resolution=tier)
    return video_quote(_with_cost(MediaQuote(key, tier or "image", int(count), credits, {
        **base, "model": key, "currency": rate["currency"], "per_image": str(per_image), "images": int(count),
        "source": rate.get("source"), "priced_as": model if model in table else "default",
        **({"tier": tier} if tier else {}),
    }), cost, cost_snap, (rate.get("rule_ids") or {}).get(tier) or rate.get("rule_id")), video_ratio(data))


def quote_transcription(model_id: str, duration_sec: float | None, *, rates: dict | None = None) -> MediaQuote:
    """Credits for speech-to-text: whole minutes of audio × the engine's per-minute price."""
    data = rates if rates is not None else catalogue()
    base = {"version": data["version"], "verified_at": data["verified_at"], "kind": STT_KIND}
    model = (model_id or "").rsplit("/", 1)[-1]
    rate = (data.get("media", {}).get("stt") or {}).get(model)
    key = f"stt:{model or 'unknown'}"
    if not isinstance(rate, dict):
        return MediaQuote(key, "stt", 0, None, {**base, "model": key, "reason": f"No verified price for {model}"})
    if duration_sec is None or duration_sec <= 0:
        return MediaQuote(key, "stt", 0, None, {**base, "model": key, "reason": "Audio duration not reported"})
    minutes = max(int(rate.get("min_minutes", 1)), math.ceil(float(duration_sec) / 60 - 1e-9))
    per_minute = Decimal(str(rate["per_minute"]))
    if not per_minute.is_finite() or per_minute < 0:
        raise ValueError("Invalid media rate")
    credits = (per_minute * minutes).quantize(PRECISION)
    cost, cost_snap = _unit_cost(rate, "per_minute", minutes, data)
    return video_quote(_with_cost(MediaQuote(key, "stt", minutes, credits, {
        **base, "model": key, "currency": rate["currency"], "per_minute": str(per_minute),
        "minutes_billed": minutes, "duration_sec": float(duration_sec), "source": rate.get("source"),
    }), cost, cost_snap, rate.get("rule_id")), video_ratio(data))


def quote_hot_trends(source: str, *, rates: dict | None = None) -> MediaQuote:
    """Credits for one live hot-list collection (cache hits are never billed)."""
    data = rates if rates is not None else catalogue()
    base = {"version": data["version"], "verified_at": data["verified_at"], "kind": TRENDS_KIND}
    table = data.get("media", {}).get("hot-trends") or {}
    rate = table.get(source) if isinstance(table.get(source), dict) else table.get("default")
    key = f"hot-trends:{source}"
    if not isinstance(rate, dict):
        return MediaQuote(key, "fetch", 0, None, {**base, "model": key, "reason": f"No verified price for {source}"})
    per_fetch = Decimal(str(rate["per_fetch"]))
    if not per_fetch.is_finite() or per_fetch < 0:
        raise ValueError("Invalid media rate")
    cost, cost_snap = _unit_cost(rate, "per_fetch", 1, data)
    return _with_cost(MediaQuote(key, "fetch", 1, per_fetch.quantize(PRECISION), {
        **base, "model": key, "currency": rate["currency"], "per_fetch": str(per_fetch), "source": rate.get("source"),
    }), cost, cost_snap, rate.get("rule_id"))


def quote_voice_call(model_id: str, snapshot: dict, duration_sec: float) -> MediaQuote:
    """A voice call's price: its tokens by modality at ``media.voice-realtime`` prices.

    ``snapshot`` is the call meter's final one (``voice.meter.CallMeter``): the
    provider's own usage, plus an estimate for replies whose usage never
    arrived (spoken audio is billed whether or not it was heard).
    """
    from voice.meter import call_prices
    prices = call_prices(model_id)
    minutes = math.ceil(duration_sec / 60) if duration_sec > 0 else 0
    base = {"model": model_id, "currency": "CNY", "tokens": snapshot.get("tokens", {}),
            "provisional_yuan": snapshot.get("provisional_yuan"), "unreported_rounds": snapshot.get("unreported_rounds")}
    if prices.rates is None:
        return MediaQuote(model_id, "", minutes, None, {**base, "reason": "No verified price for this voice model"})
    credits = Decimal(snapshot["total_yuan"]).quantize(PRECISION)
    quote = MediaQuote(model_id, "", minutes, credits, {
        **base, "per_million": {key: str(value) for key, value in prices.rates.items()},
        "verified_at": prices.date, "source": prices.source})
    data = catalogue()
    entry = (data.get("media", {}).get("voice-realtime") or {}).get(model_id) or {}
    cost = (entry.get("cost") or {}) if isinstance(entry, dict) else {}
    per = cost.get("per_million") if isinstance(cost, dict) else None
    if isinstance(per, dict) and all(m in per for m in ("input_text", "input_audio", "output_text", "output_audio")):
        fx = cost_fx(data, str(cost.get("currency", "CNY")).upper())
        tokens = snapshot.get("tokens") or {}
        total = sum((Decimal(int(tokens.get(m, 0))) * Decimal(str(per[m])) * fx for m in per), Decimal(0)) / Decimal(1_000_000)
        return video_quote(_with_cost(quote, total.quantize(PRECISION),
                          cost_snapshot(cost, extra={"per_million": {m: str(v) for m, v in per.items()}}), entry.get("rule_id")),
                           video_ratio(data))
    return video_quote(_with_cost(quote, None, None, entry.get("rule_id")), video_ratio(data))


async def settle_voice_call(*, call_id: str, workspace_id: str, user_id: str, session_id: str | None,
                            model_id: str, snapshot: dict, duration_sec: float, hold: Hold | None = None,
                            db=None) -> Decimal | None:
    """Record (and in enforce, charge) one finished call, once (keyed on the call). Nothing said, nothing billed.

    ``hold`` is the call's reservation (``admit_voice_call``), dropped with the
    charge, or alone when there is nothing to charge.
    """
    price = quote_voice_call(model_id, snapshot, duration_sec)
    if price.credits is not None and price.credits <= 0:
        if hold and db is not None:
            await _drop_hold(db, hold.key)
        elif hold:
            await hold.release()
        return None
    return await settle(key=f"voice:{call_id}", workspace_id=workspace_id, user_id=user_id, session_id=session_id,
                        price=price, kind=VOICE_KIND, quantity_known=True,
                        tokens={**snapshot.get("tokens", {}), "duration_sec": round(duration_sec, 1),
                                "call_id": call_id, "model": model_id},
                        default_title="语音通话", title="语音通话", hold=hold, db=db)


async def precheck_compose(session_id: str | None) -> None:
    """Enforce-mode gate before a paid submit. Shadow/off never refuse."""
    if billing_mode() != "enforce":
        return
    from db.base import get_db_session
    async with get_db_session() as db:
        await precheck_compose_in_tx(db, session_id)


async def precheck_compose_in_tx(db, session_id: str | None) -> None:
    if billing_mode() != "enforce":
        return
    from db.models.session import Session
    from billing.creative_team import is_creative_team
    from billing.subscriptions import ensure_period_allowance

    session = await db.get(Session, session_id or "")
    if session is None:
        raise BillingError("BILLING_SESSION_REQUIRED", "A billable session is required")
    account = await lock_balance(db, session.workspace_id)
    await ensure_period_allowance(db, account, datetime.now(timezone.utc), legacy_partner_weekly=bool(session.api_key_id))
    if not await is_creative_team(db, session.workspace_id):
        await require_spendable_balance(db, account)


#: How long an unsettled job keeps holding credits. Generation and compose
#: finish in minutes; a job stuck longer must not lock a workspace forever.
HOLD_WINDOW = timedelta(hours=24)
#: Job states whose charge has either landed or will never come.
_NO_HOLD_STATUSES = ("completed", "failed", "cancelled", "transfer_failed")


def holds_unsettled_job(excluded, recent_since):
    """Both budgets retain a recent unresolved provider liability until settlement or expiry."""
    from sqlalchemy import JSON, and_, func, or_, type_coerce
    from db.models.video_job import VideoJob

    result = type_coerce(VideoJob.result_data, JSON)
    request = type_coerce(VideoJob.request_data, JSON)
    outcome = result["submit_error"]["submission_outcome"].as_string()
    unknown = and_(VideoJob.provider_task_id.is_(None), or_(
        outcome == "ambiguous",
        and_(outcome.is_(None), or_(
            VideoJob.error.startswith("Submission outcome may be ambiguous;"),
            and_(VideoJob.status == "cancelled", or_(VideoJob.error == "cancelled", VideoJob.error.startswith("cancelled locally"))),
            and_(VideoJob.kind == "compose", VideoJob.status == "failed",
                 request["client_token"].as_string().is_not(None),
                 ~VideoJob.error.startswith("IMS Forbidden:"), ~VideoJob.error.startswith("IMS InvalidParameter"),
                 ~VideoJob.error.startswith("IMS NotConfigured:"), ~VideoJob.error.startswith("not submitted:")),
        )),
    ))
    return or_(VideoJob.status.not_in(excluded), and_(func.coalesce(VideoJob.started_at, VideoJob.created_at) >= recent_since,
               or_(unknown, result["ims_settlement_pending"].as_boolean().is_(True),
                   result["settlement_pending"].as_boolean().is_(True))))


def job_hold(job: Any) -> Decimal:
    """Credits an unsettled job will be charged, from what was saved on it at submission; 0 if unknown."""
    request = job.request_data if isinstance(job.request_data, dict) else {}
    raw = request.get("balance_hold")
    quote = request.get("billing_quote")
    if raw is None:
        raw = quote.get("credits") if isinstance(quote, dict) else None
    try:
        amount = Decimal(str(raw)) if raw is not None else Decimal(0)
    except ArithmeticError:
        return Decimal(0)
    if not amount.is_finite() or amount <= 0:
        return Decimal(0)
    basis = snapshot_ratio(quote.get("snapshot") if isinstance(quote, dict) else None)
    return amount * video_ratio() / basis


async def workspace_in_flight(db, workspace_id: str, *, exclude_job_id: str | None = None,
                              exclude_hold: str | None = None) -> Decimal:
    """Credits of this workspace's paid jobs that were submitted but are not settled yet.

    Generation and compose are charged when the job finishes, minutes after
    submit, and the video skill submits every shot of a round at once. So
    the balance alone says nothing about what is already committed: 11-11 a
    workspace with 252 credits passed seven concurrent 72-credit submits.
    Held calls count too, live voice calls among them; ``exclude_hold`` is
    the key of the one asking for more.
    """
    from sqlalchemy import func, select

    from billing.credit_cap import IN_FLIGHT_JOB_KINDS, SETTLE_KEY_PREFIX
    from db.models.billing import UsageEvent
    from db.models.session import Session
    from db.models.video_job import VideoJob

    since = datetime.now(timezone.utc).replace(tzinfo=None) - HOLD_WINDOW
    jobs = (await db.execute(
        select(VideoJob).join(Session, Session.id == VideoJob.session_id).where(
            Session.workspace_id == workspace_id, func.coalesce(VideoJob.started_at, VideoJob.created_at) >= since,
            VideoJob.kind.in_(IN_FLIGHT_JOB_KINDS), holds_unsettled_job(_NO_HOLD_STATUSES, since))
    )).scalars().all()
    jobs = [job for job in jobs if job.id != exclude_job_id]
    from billing.image_charges import in_flight
    image_hold = await in_flight(db, workspace_id=workspace_id, exclude_key=exclude_hold)
    if not jobs:
        return image_hold
    keys = [SETTLE_KEY_PREFIX[job.kind] + job.id for job in jobs]
    settled = set((await db.execute(
        select(UsageEvent.idempotency_key).where(UsageEvent.idempotency_key.in_(keys)))).scalars().all())
    return sum((job_hold(job) for job in jobs if SETTLE_KEY_PREFIX[job.kind] + job.id not in settled), image_hold)


def _credits_text(value: Decimal) -> str:
    if 0 < value < Decimal("0.01"):
        return "不到 0.01"
    return format(value.quantize(Decimal("0.01")), "f")


class InsufficientMediaCredits(BillingError):
    def __init__(self, *, step: str, credits: Decimal | None, balance: Decimal, in_flight: Decimal):
        self.required = credits
        self.available = max(balance - in_flight, Decimal(0))
        self.shortfall = max(credits - self.available, Decimal(0)) if credits is not None else None
        cost = f"预计需 {_credits_text(credits)} 积分，" if credits is not None else ""
        gap = f"，还差 {_credits_text(self.shortfall)} 积分" if self.shortfall else ""
        super().__init__(
            "INSUFFICIENT_CREDITS",
            f"积分不足：这一步（{step}）{cost}当前余额 {_credits_text(max(balance, Decimal(0)))}，"
            f"进行中的任务还将扣 {_credits_text(in_flight)}，可用 {_credits_text(self.available)} 积分{gap}。"
            "本次未提交、未扣费。请补充积分，或调整剩余片段的时长或清晰度。",
        )


_hold_locks: dict[str, asyncio.Lock] = {}
_hold_users: dict[str, int] = {}


@asynccontextmanager
async def _workspace_lock(workspace_id: str) -> AsyncIterator[None]:
    """Serialise submits of one workspace in this process (the balance row lock does it across processes)."""
    lock = _hold_locks.setdefault(workspace_id, asyncio.Lock())
    _hold_users[workspace_id] = _hold_users.get(workspace_id, 0) + 1
    try:
        async with lock:
            yield
    finally:
        _hold_users[workspace_id] -= 1
        if _hold_users[workspace_id] <= 0:
            _hold_users.pop(workspace_id, None)
            _hold_locks.pop(workspace_id, None)


@asynccontextmanager
async def hold_for_submit(session_id: str | None, *, credits: Decimal | None, step: str,
                          exclude_job_id: str | None = None, already_admitted: bool = False,
                          workspace_id: str | None = None) -> AsyncIterator[None]:
    """Admit one paid submit only if the balance still covers it after everything in flight.

    Enforce mode only. Holds the workspace's balance row lock until the body
    has written (or priced) the job row, so concurrent submits of one
    workspace, in any process, are checked one after another and each sees
    the jobs admitted before it. ``credits`` None (no price known up front)
    only requires a positive balance, the old rule. ``already_admitted`` is
    an idempotent re-submit of an existing job: nothing new is bought.
    """
    if billing_mode() != "enforce" or already_admitted:
        yield
        return
    from db.base import get_db_session
    from db.models.session import Session

    legacy_partner_weekly = False
    if workspace_id is None:
        async with get_db_session() as db:
            session = await db.get(Session, session_id or "")
        if session is None:
            raise BillingError("BILLING_SESSION_REQUIRED", "A billable session is required")
        workspace_id = session.workspace_id
        legacy_partner_weekly = bool(getattr(session, "api_key_id", None))
    async with _workspace_lock(workspace_id), get_db_session() as db:
        account = await lock_balance(db, workspace_id)
        await check_room_locked(db, account, step, credits, exclude_job_id,
                                legacy_partner_weekly=legacy_partner_weekly, session_id=session_id)
        yield


#: ``image_charge_reservations`` key prefix of a held provider call: no outputs, dropped by its own settlement.
HELD_PREFIX = "held:"


@dataclass
class Hold:
    """A held reservation's key; ``released`` once a committed transaction dropped it."""
    key: str
    released: bool = False

    async def release(self) -> None:
        """Drop the hold unless its settlement already did; a failure leaves it to expire."""
        if self.released:
            return
        from db.base import get_db_session
        try:
            async with get_db_session() as db:
                await _drop_hold(db, self.key)
            self.released = True
        except Exception:
            # Room only: the row stops counting after HOLD_WINDOW and recovery deletes it.
            log.warning("Held call release deferred key=%s", self.key, exc_info=True)


def _held_row(key: str, *, workspace_id: str, user_id: str, session_id: str | None, price: MediaQuote,
              now: datetime):
    from db.models.billing import ImageChargeReservation

    return ImageChargeReservation(
        key=key, workspace_id=workspace_id, user_id=user_id, session_id=session_id or "",
        first_asset_id="", asset_ids=[], model=price.model_id, tier=price.tier, credits=price.credits,
        credits_per_cny=snapshot_ratio(price.snapshot),
        price={"model_id": price.model_id, "tier": price.tier, "snapshot": price.snapshot, "cost": None},
        created_at=now, check_after=now + HOLD_WINDOW)


@asynccontextmanager
async def hold_call(session_id: str | None, *, workspace_id: str, user_id: str, price: MediaQuote, step: str,
                    already_admitted: bool = False) -> AsyncIterator[Hold | None]:
    """Admit one paid provider call against the workspace's room, then run it without the balance lock.

    ``hold_for_submit`` keeps the lock while its body writes a job row. A
    body that waits for a provider would make every other paid admission of
    the workspace wait with it (and, on PostgreSQL, every model step that
    locks the same balance row). Here the room check writes a held
    reservation that ``workspace_in_flight`` counts, and commits before the
    body runs. The body passes the yielded hold to ``settle(hold=...)``,
    which drops it in the transaction that books the actual price; leaving
    the block releases a hold that was not consumed. A worker that dies
    mid-call leaves the row: it stops counting after ``HOLD_WINDOW`` and
    ``ImageChargeRecovery`` then deletes it, charging nothing.

    Enforce mode only; elsewhere, and for an ``already_admitted`` call whose
    output exists, nothing is held and the hold is None.
    """
    if billing_mode() != "enforce" or already_admitted:
        yield None
        return
    from uuid import uuid4

    from db.base import get_db_session

    hold = Hold(f"{HELD_PREFIX}{uuid4().hex}")
    async with _workspace_lock(workspace_id), get_db_session() as db:
        account = await lock_balance(db, workspace_id)
        await check_room_locked(db, account, step, price.credits, session_id=session_id)
        db.add(_held_row(hold.key, workspace_id=workspace_id, user_id=user_id, session_id=session_id, price=price,
                         now=datetime.now(timezone.utc)))
    try:
        yield hold
    finally:
        await hold.release()


async def _drop_hold(db, key: str) -> None:
    from sqlalchemy import delete

    from db.models.billing import ImageChargeReservation

    await db.execute(delete(ImageChargeReservation).where(ImageChargeReservation.key == key))


#: What a live voice call reserves at a time past its tail, in CNY like its
#: meter: several minutes of the dearer realtime model. Before the call has
#: spent its reservation it reserves the next window, as far as the
#: workspace's room goes.
VOICE_HOLD_YUAN = Decimal("1")
#: After a top-up the room could not fill, ask again no sooner than this.
VOICE_TOP_UP_RETRY_SECONDS = 30.0


def voice_hold_key(call_id: str) -> str:
    """The call's reservation is keyed on the call, so whoever settles the call drops it too."""
    return f"{HELD_PREFIX}voice:{call_id}"


@dataclass
class CallCredit:
    """What a live voice call may spend (CNY, its meter's unit) before it must reserve more.

    ``limit`` None: nothing is reserved and nothing ends the call for credits
    (shadow or off, or a creative team). Otherwise ``hold`` is the
    reservation every other admission of the workspace counts in flight.

    Every check takes the call's ``tail`` (``voice.meter.CallMeter.tail_yuan``):
    what it still costs once told to stop, the reply in progress and the
    goodbye. The reservation keeps the tail covered, so the call stops while
    its last words are still paid for.
    """
    workspace_id: str
    user_id: str
    session_id: str
    model: str
    hold: Hold | None = None
    limit: Decimal | None = None
    retry_at: float = 0.0

    def exhausted(self, spent: Decimal, tail: Decimal) -> bool:
        """Only the tail is left of what the call reserved."""
        return self.limit is not None and self.limit - spent < tail

    def due(self, spent: Decimal, tail: Decimal, now: float) -> bool:
        """Less than half a window left past the tail, and not just refused by the room."""
        return self.limit is not None and self._short(spent, tail) and now >= self.retry_at

    def _short(self, spent: Decimal, tail: Decimal) -> bool:
        return self.limit - spent - tail < VOICE_HOLD_YUAN / 2

    def _row(self, amount: Decimal, now: datetime):
        ratio = video_ratio()
        return _held_row(self.hold.key, workspace_id=self.workspace_id, user_id=self.user_id,
                         session_id=self.session_id, now=now,
                         price=MediaQuote(self.model, "voice_call", 0, amount * ratio, {"credits_per_cny": str(ratio)}))

    async def top_up(self, spent: Decimal, tail: Decimal, now: float) -> None:
        """Reserve up to a window past ``spent`` and the tail out of what the rest of the workspace leaves;
        never shrinks.

        Each top-up re-admits the reservation, so a call longer than
        ``HOLD_WINDOW`` keeps it counted (and a row recovery already
        removed is written again).
        """
        from db.base import get_db_session
        from db.models.billing import ImageChargeReservation

        try:
            target = self.limit
            async with _workspace_lock(self.workspace_id), get_db_session() as db:
                account = await lock_balance(db, self.workspace_id)
                room = await _room_locked(db, account, exclude_hold=self.hold.key)
                if room is not None:
                    balance, others = room
                    target = max(self.limit, min(spent + tail + VOICE_HOLD_YUAN, (balance - others) / video_ratio()))
                if target > self.limit:
                    fresh = self._row(target, datetime.now(timezone.utc))
                    row = await db.get(ImageChargeReservation, self.hold.key)
                    if row is None:
                        db.add(fresh)
                    else:
                        for column in ("credits", "credits_per_cny", "price", "created_at", "check_after"):
                            setattr(row, column, getattr(fresh, column))
            self.limit = target  # committed
        except Exception:
            log.warning("Voice call top-up deferred key=%s", self.hold.key, exc_info=True)
        if self._short(spent, tail):
            self.retry_at = now + VOICE_TOP_UP_RETRY_SECONDS

    async def release(self, db) -> None:
        """Drop the reservation in the caller's transaction, the one that ends the call without billing it (a call
        that never connected, or one the stale-call sweep billed first): it goes when the call ends, or the call
        stays active with it for the sweep (``voice.calls.finish_stale``)."""
        if self.hold is not None:
            await _drop_hold(db, self.hold.key)


async def admit_voice_call(workspace_id: str, *, user_id: str, session_id: str, model: str,
                           open_call) -> tuple[str, CallCredit]:
    """Admit a call: its row and its first reservation in one transaction, under the balance lock.

    ``open_call(db)`` writes the call row and returns its id. In enforce mode
    the call is refused unless what the workspace has left after what it has
    in flight pays for the greeting and the goodbye, which are billed whatever
    happens next (the meter's tail before the call); otherwise it reserves up
    to that tail and ``VOICE_HOLD_YUAN`` of what is left.
    """
    from contextlib import nullcontext

    from db.base import get_db_session
    from voice.meter import CallMeter, call_prices

    credit = CallCredit(workspace_id, user_id, session_id, model)
    enforce = billing_mode() == "enforce"
    async with (_workspace_lock(workspace_id) if enforce else nullcontext()), get_db_session() as db:
        room = None
        if enforce:
            room = await _room_locked(db, await lock_balance(db, workspace_id))
        if room is not None:
            balance, in_flight = room
            available, tail = (balance - in_flight) / video_ratio(), CallMeter(call_prices(model).rates).tail_yuan()
            if balance <= 0 or available < tail:
                raise BillingError("INSUFFICIENT_CREDITS", "积分不足，请先充值后继续")
            credit.limit = min(available, tail + VOICE_HOLD_YUAN)
        call_id = await open_call(db)
        if credit.limit is not None:
            credit.hold = Hold(voice_hold_key(call_id))
            db.add(credit._row(credit.limit, datetime.now(timezone.utc)))
    return call_id, credit


async def _room_locked(db, account, *, exclude_job_id=None, exclude_hold=None,
                       legacy_partner_weekly=False) -> tuple[Decimal, Decimal] | None:
    """(balance less pending refunds, in flight) under the caller's balance lock; None: never refused for room."""
    from billing.subscriptions import ensure_period_allowance
    await ensure_period_allowance(db, account, datetime.now(timezone.utc), legacy_partner_weekly=legacy_partner_weekly)
    from billing.creative_team import is_creative_team
    if await is_creative_team(db, account.workspace_id):
        # A creative team is metered at normal prices but never refused for room.
        return None
    from billing.refunds import held_video_credits

    balance = account.balance - await held_video_credits(db, account.workspace_id)
    return balance, await workspace_in_flight(db, account.workspace_id, exclude_job_id=exclude_job_id,
                                              exclude_hold=exclude_hold)


async def check_room_locked(db, account, step, credits, exclude_job_id=None, *, legacy_partner_weekly=False,
                            session_id: str | None = None):
    room = await _room_locked(db, account, exclude_job_id=exclude_job_id, legacy_partner_weekly=legacy_partner_weekly)
    if room is None:
        return
    balance, in_flight = room
    need = Decimal(credits) if credits is not None and credits > 0 else Decimal(0)
    if balance <= 0 or balance - in_flight < need:
        from billing.partner import is_partner_session

        # Partner API sessions see amounts in their own credits.
        ratio = video_ratio() if await is_partner_session(db, session_id, workspace_id=account.workspace_id) else Decimal(1)
        raise InsufficientMediaCredits(step=step, credits=credits / ratio if credits is not None else None,
                                       balance=balance / ratio, in_flight=in_flight / ratio)


def _settled_compose_quote(saved: dict, duration_sec: float | None) -> MediaQuote:
    """Apply the approved tariff and never exceed the accepted reservation."""
    snapshot = saved["snapshot"]
    amount = Decimal(saved["credits"]) if saved["credits"] is not None else None
    cost = Decimal(snapshot["cost_credits"]) if snapshot.get("cost_credits") is not None else None
    quote = MediaQuote(saved["model_id"], saved["tier"], saved["quantity"], amount, snapshot, cost)
    agreed = snapshot.get("duration_sec")
    if (amount is None or duration_sec is None or agreed is None
            or not math.isfinite(duration_sec) or not 0 < duration_sec < agreed):
        return quote

    ratio = snapshot_ratio(snapshot)
    seconds = math.ceil(duration_sec - 1e-9)
    if snapshot.get("model") == "footage-compose":
        from billing.footage import quote_compose as quote_footage

        price = quote_footage(duration_sec, rates={
            "version": snapshot.get("version"),
            "credits_per_cny": str(ratio),
            "media": {"footage": {"compose_ladder": snapshot["ladder"],
                                  "compose_per_extra_minute": snapshot["per_extra_minute"],
                                  "source": snapshot.get("source")}},
        })
        return MediaQuote(quote.model_id, quote.tier, price.minutes_billed, min(amount, price.credits),
                          {**snapshot, "duration_sec": duration_sec, "approved_duration_sec": agreed}, cost)
    if "per_second" in snapshot:
        step = snapshot["round_seconds"]
        quantity = max(snapshot["min_seconds"], math.ceil(seconds / step) * step)
        unit, rate = "seconds_billed", Decimal(snapshot["per_second"])
    elif "per_minute" in snapshot:
        quantity = max(snapshot.get("min_minutes", 1), math.ceil(seconds / 60))
        unit, rate = "minutes_billed", Decimal(snapshot["per_minute"])
    else:
        return quote
    credits = min(amount, (rate * quantity).quantize(PRECISION) * ratio)
    return MediaQuote(quote.model_id, quote.tier, quantity, credits,
                      {**snapshot, unit: quantity, "duration_sec": duration_sec, "approved_duration_sec": agreed}, cost)


async def settle_compose(job, asset, *, width: int, height: int, duration_sec: float | None) -> Decimal | None:
    """Settle once from the accepted quote, or resolve the tariff for an unquoted legacy job."""
    if asset is None:
        return None
    admitted_at = getattr(job, "started_at", None) or getattr(job, "created_at", None)
    saved = (getattr(job, "request_data", None) or {}).get("billing_quote")
    if saved is not None:
        price = _settled_compose_quote(saved, duration_sec)
    else:
        from billing.partner import quote_compose_for_session

        price = await quote_compose_for_session(job.session_id, width, height, duration_sec)
    tokens = {"duration_sec": duration_sec, "tier": price.tier}
    if price.tier != "footage":
        unit = "seconds_billed" if "per_second" in price.snapshot else "minutes_billed"
        tokens[unit] = price.minutes_billed
    title = "成片" if price.tier == "footage" else "视频合成"
    return await settle(key=f"compose:{job.id}", workspace_id=asset.workspace_id, user_id=job.user_id,
                        session_id=job.session_id, admitted_at=admitted_at, price=price, kind=USAGE_KIND,
                        quantity_known=duration_sec is not None or saved is not None,
                        tokens=tokens, default_title=title, title=title if price.tier == "footage" else None)


async def settle_generation(job, asset, *, model_id: str, resolution: str | None, duration_sec: float | None) -> Decimal | None:
    """Record (and in enforce, charge) one completed generated shot. Idempotent on job id."""
    if asset is None:
        return None
    saved = (getattr(job, "request_data", None) or {}).get("billing_quote")
    if saved is not None:
        # Only server-created, complete quotes are persisted at submission.
        # A corrupt snapshot must not silently fall back to today's price.
        snapshot = saved["snapshot"]
        amount = Decimal(saved["credits"])
        per_second = Decimal(snapshot["per_second"])
        quantity = saved["quantity"]
        expected_id = f"video-gen:{model_id.rsplit('/', 1)[-1]}:{resolution or '?'}"
        if (saved["model_id"] != expected_id or saved["tier"] != resolution
                or not duration_sec or quantity != math.ceil(duration_sec)
                or not amount.is_finite() or amount < 0
                or not per_second.is_finite() or per_second < 0
                or (per_second * quantity).quantize(PRECISION) * snapshot_ratio(snapshot) != amount):
            raise ValueError("Invalid stored video generation quote")
        cost = Decimal(snapshot["cost_credits"]) if snapshot.get("cost_credits") is not None else None
        price = MediaQuote(saved["model_id"], saved["tier"], quantity, amount, snapshot, cost)
    else:
        from billing.partner import quote_generation_for_session

        price = await quote_generation_for_session(job.session_id, model_id, resolution, duration_sec)
    return await settle(key=f"generate:{job.id}", workspace_id=asset.workspace_id, user_id=job.user_id,
                        session_id=job.session_id, admitted_at=getattr(job, "created_at", None), price=price, kind=GENERATION_KIND,
                        quantity_known=bool(duration_sec and duration_sec > 0),
                        tokens={"duration_sec": duration_sec, "seconds_billed": price.minutes_billed, "resolution": resolution, "model": model_id},
                        default_title="视频生成")


async def settle_image(*, key: str, workspace_id: str, user_id: str, session_id: str | None,
                       model_id: str, count: int, tier: str | None = None,
                       legacy_blank_key: bool = False, admitted_at: datetime | None = None) -> Decimal | None:
    """Record (and in enforce, charge) one image_gen call that stored ``count`` images.

    ``key`` must be stable per call (the tool-call part id): a retried call
    that stores the same images is one charge.
    """
    from billing.image_charges import delivered_quote
    from db.base import get_db_session
    from db.models.billing import ImageChargeReservation

    if not workspace_id:
        return None
    async with get_db_session() as db:
        mode = billing_mode()
        account = await lock_balance(db, workspace_id) if mode != "off" else None
        from billing.credit_cap import lock_reservation
        await lock_reservation(db, session_id)
        if legacy_blank_key:
            from sqlalchemy import select
            from db.models.billing import UsageEvent
            # Some old crash-recovery attempts used the bare key for every
            # no-Part image. A booked bare entry cannot identify which image
            # was paid. Do not debit that owner again on ambiguous evidence.
            booked = set(await db.scalars(select(UsageEvent.idempotency_key).where(
                UsageEvent.idempotency_key.in_((key, "image:")), UsageEvent.kind == IMAGE_KIND,
                UsageEvent.workspace_id == workspace_id, UsageEvent.user_id == user_id,
                UsageEvent.session_id == session_id)))
            if booked == {"image:"}:
                raise BillingError("IMAGE_SETTLEMENT_REVIEW", "Historical image charge has no per-operation identity")
        hold = await db.get(ImageChargeReservation, key, with_for_update=True)
        if hold and (hold.workspace_id, hold.user_id, hold.session_id, hold.model, hold.tier) != (
                workspace_id, user_id, session_id, model_id, tier):
            raise BillingError("IMAGE_RESERVATION_CONFLICT", "Image settlement identity changed")
        if mode == "off":
            if hold:
                await db.delete(hold)
            return None
        price = delivered_quote(hold, count) if hold else quote_image(model_id, count, tier=tier)
        amount = await settle_locked(db, account, key=key, workspace_id=workspace_id, user_id=user_id,
                            session_id=session_id, admitted_at=hold.created_at if hold else admitted_at,
                            price=price, kind=IMAGE_KIND, quantity_known=count > 0,
                            tokens={"images": count, "model": model_id, **({"tier": tier} if tier else {})},
                            default_title="图片生成")
        if hold:
            await db.delete(hold)
        return amount


async def settle_transcription(job, *, workspace_id: str, model_id: str, duration_sec: float | None) -> Decimal | None:
    """Record (and in enforce, charge) one completed transcription. Idempotent on job id."""
    price = quote_transcription(model_id, duration_sec)
    return await settle(key=f"transcribe:{job.id}", workspace_id=workspace_id, user_id=job.user_id,
                        session_id=job.session_id, admitted_at=getattr(job, "created_at", None), price=price, kind=STT_KIND,
                        quantity_known=bool(duration_sec and duration_sec > 0),
                        tokens={"duration_sec": duration_sec, "minutes_billed": price.minutes_billed, "model": model_id},
                        default_title="语音转写")


async def settle_hot_trends(*, snapshot_id: str, source: str, workspace_id: str, user_id: str,
                            session_id: str | None, item_count: int) -> Decimal | None:
    """One row per live collection, keyed on the snapshot; the cached readers pay nothing."""
    price = quote_hot_trends(source)
    return await settle(
        key=f"hot_trends:{snapshot_id}", workspace_id=workspace_id, user_id=user_id, session_id=session_id,
        price=price, kind=TRENDS_KIND, quantity_known=True,
        tokens={"source": source, "items": item_count, "fetches": 1}, default_title="热点采集",
    )


async def settle(*, key: str, workspace_id: str, user_id: str, session_id: str | None, price: MediaQuote,
                 kind: str, quantity_known: bool, tokens: dict[str, Any], default_title: str,
                 title: str | None = None, admitted_at: datetime | None = None,
                 hold: Hold | None = None, db=None) -> Decimal | None:
    """One ``usage_events`` row per key; ledger post only in enforce.

    Status: ``unreported`` when the billable quantity never arrived (visible,
    never free), ``unpriced`` when the size/model has no verified price,
    else ``charged`` (enforce) or ``shadow``. Returns credits for
    charged/shadow, None otherwise. ``hold`` is what ``hold_call`` gave
    this call; it is dropped in the same transaction, under the balance lock,
    so the room never counts the price twice or not at all. With ``db`` the
    caller's transaction books it and the caller commits.
    """
    from contextlib import nullcontext

    from db.base import get_db_session

    if billing_mode() == "off" or not workspace_id:
        return None
    async with (get_db_session() if db is None else nullcontext(db)) as session:
        amount = await settle_locked(session, None, key=key, workspace_id=workspace_id, user_id=user_id,
                                     session_id=session_id, price=price, kind=kind, quantity_known=quantity_known,
                                     tokens=tokens, default_title=default_title, title=title, admitted_at=admitted_at)
        if hold:
            await _drop_hold(session, hold.key)
    if hold and db is None:
        hold.released = True  # committed: the holder's exit has nothing left to drop
    return amount


async def settle_locked(db, account, *, key: str, workspace_id: str, user_id: str, session_id: str | None,
                        price: MediaQuote, kind: str, quantity_known: bool, tokens: dict[str, Any],
                        default_title: str, title: str | None = None, admitted_at: datetime | None = None) -> Decimal | None:
    """Record the usage and debit together with the caller's changes under its balance lock."""
    from sqlalchemy import select

    from core.identifier import ascending as generate_id
    from db.models.billing import UsageEvent
    from db.models.session import Session

    mode = billing_mode()
    if mode == "off":
        return None
    session = await db.get(Session, session_id) if session_id else None
    from billing.partner import spends_partner_credits
    uses_video_meter = await spends_partner_credits(db, session)
    meter = meter_for_usage(kind, partner=uses_video_meter)
    if meter == VIDEO:
        price = rebase_video_quote(price, video_ratio())
        if account is None:
            account = await lock_balance(db, workspace_id)
        from billing.credit_cap import MEDIA_KINDS, lock_reservation
        if kind in MEDIA_KINDS:
            await lock_reservation(db, session_id)
    existing = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == key))
    if existing is not None:
        return existing.credits
    if not quantity_known:
        status = "unreported"
    elif price.credits is None:
        status = "unpriced"
    else:
        status = "charged" if mode == "enforce" else "shadow"
    values = dict(
        id=generate_id("usage"), idempotency_key=key, workspace_id=workspace_id,
        user_id=user_id, session_id=session_id or "", message_id=None,
        session_title=title or (session.title if session and session.title else default_title),
        model_id=price.model_id, kind=kind, meter=meter, tokens=tokens, total_tokens=0,
        credits=price.credits, cost_credits=price.cost, credits_per_cny=snapshot_ratio(price.snapshot),
        status=status, pricing=price.snapshot,
        media_admitted_at=admitted_at,
        created_at=datetime.now(timezone.utc),
    )
    if meter == GPT:
        # A quota-only event does not lock or create a video balance.
        if db.bind.dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        written = await db.scalar(insert(UsageEvent).values(**values)
            .on_conflict_do_nothing(index_elements=["idempotency_key"]).returning(UsageEvent.id))
        if written is None:
            return await db.scalar(select(UsageEvent.credits).where(UsageEvent.idempotency_key == key))
    else:
        event = UsageEvent(**values)
        db.add(event)
        from billing.creative_team import is_creative_team
        if status == "charged" and not await is_creative_team(db, workspace_id):
            post_ledger(db, account, amount=-price.credits, kind="usage", reference_id=event.id,
                        key=f"usage:{event.id}", ratio=snapshot_ratio(price.snapshot))
    return price.credits if status in ("charged", "shadow") else None
