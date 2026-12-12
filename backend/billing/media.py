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
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, AsyncIterator

from billing.denomination import rebase_video_quote, snapshot_ratio, video_quote, video_ratio
from billing.meter import GPT, VIDEO, meter_for_usage
from billing.pricing import PRECISION, catalogue, cost_fx, cost_snapshot
from billing.service import BillingError, billing_mode, lock_balance, post_ledger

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
    # A vendor that doubles a long take's whole price is sold the same way.
    multiplier = max([Decimal(1), *(Decimal(str(band["multiplier"])) for band in table.get("duration_bands") or []
                                    if seconds > int(band["above_seconds"]))])
    credits = (per_second * multiplier * seconds).quantize(PRECISION)
    cost, cost_snap = _unit_cost(table, "per_second", seconds, data, resolution=resolution, seconds=seconds)
    return video_quote(_with_cost(MediaQuote(key, resolution, seconds, credits, {
        **base, "model": key, "currency": table["currency"], "per_second": str(per_second),
        "verified_at": table.get("verified_at", base["verified_at"]),
        "seconds_billed": seconds, "duration_sec": float(duration_sec), "source": table.get("source"),
        **({"multiplier": str(multiplier)} if multiplier != 1 else {}),
    }), cost, cost_snap, (table.get("rule_ids") or {}).get(resolution)), video_ratio(data))


def with_input_fees(price: MediaQuote, *, images: int = 0, video_seconds: float = 0,
                    rates: dict | None = None) -> MediaQuote:
    """Add a vendor's reference-material fees to a generation quote.

    A rate entry opts in with ``inputs``: ``{"image": {"free": 5, "each":
    "0.14"}, "video": "per_second"}`` bills each image past the free ones and
    every started second of reference video at the take's own per-second
    price. A long take's multiplier applies to these fees too, as the vendor
    charges it. Partner tariffs and entries without ``inputs`` are unchanged.
    """
    parts = price.model_id.split(":")
    if price.credits is None or price.snapshot.get("partner") or len(parts) != 3:
        return price
    data = rates if rates is not None else catalogue()
    table = (data.get("media", {}).get("video-gen") or {}).get(parts[1]) or {}
    rule = table.get("inputs")
    if not isinstance(rule, dict):
        return price
    seconds = math.ceil(float(video_seconds) - 1e-9) if video_seconds and video_seconds > 0 else 0

    def fee(inputs: dict, per_second: Decimal, multiplier: Decimal) -> tuple[Decimal, int]:
        image = inputs.get("image") or {}
        billed = max(0, int(images) - int(image.get("free", 0))) if image.get("each") is not None else 0
        total = billed * Decimal(str(image.get("each", "0")))
        if inputs.get("video") == "per_second":
            total += seconds * per_second
        return (total * multiplier).quantize(PRECISION), billed

    amount, billed = fee(rule, Decimal(price.snapshot["per_second"]), Decimal(price.snapshot.get("multiplier", "1")))
    if amount <= 0:
        return price
    snapshot = {**price.snapshot, "inputs": {"images": int(images), "images_billed": billed,
                                             "video_seconds": seconds, "fee": str(amount)}}
    cost = price.cost
    cost_rule = (table.get("cost") or {}).get("inputs")
    paid = snapshot.get("cost")
    if cost is not None and isinstance(cost_rule, dict) and isinstance(paid, dict) and paid.get("per_second") is not None:
        extra, _ = fee(cost_rule, Decimal(str(paid["per_second"])), Decimal(str(paid.get("multiplier", "1"))))
        cost = cost + extra * cost_fx(data, str((table.get("cost") or {}).get("currency", "CNY")).upper())
        snapshot["cost_credits"] = str(cost)
    return MediaQuote(price.model_id, price.tier, price.minutes_billed,
                      price.credits + amount * snapshot_ratio(snapshot), snapshot, cost)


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


async def voice_credit_room(workspace_id: str) -> Decimal | None:
    """What a call may spend in CNY, the unit of its live token-cost meter.

    Raises ``INSUFFICIENT_CREDITS`` when there is nothing to spend, the rule
    ``UsageMeter.start`` applies to a model call.
    """
    if billing_mode() != "enforce":
        return None
    from db.base import get_db_session

    async with get_db_session() as db:
        account = await lock_balance(db, workspace_id)
        from billing.subscriptions import ensure_period_allowance
        await ensure_period_allowance(db, account, datetime.now(timezone.utc))
        from billing.creative_team import is_creative_team
        if await is_creative_team(db, workspace_id):
            return None
        if account.balance <= 0:
            raise BillingError("INSUFFICIENT_CREDITS", "积分不足，请先充值后继续")
        return account.balance / video_ratio()


async def settle_voice_call(*, call_id: str, workspace_id: str, user_id: str, session_id: str | None,
                            model_id: str, snapshot: dict, duration_sec: float) -> Decimal | None:
    """Record (and in enforce, charge) one finished call, once (keyed on the call). Nothing said, nothing billed."""
    price = quote_voice_call(model_id, snapshot, duration_sec)
    if price.credits is not None and price.credits <= 0:
        return None
    return await settle(key=f"voice:{call_id}", workspace_id=workspace_id, user_id=user_id, session_id=session_id,
                        price=price, kind=VOICE_KIND, quantity_known=True,
                        tokens={**snapshot.get("tokens", {}), "duration_sec": round(duration_sec, 1),
                                "call_id": call_id, "model": model_id},
                        default_title="语音通话", title="语音通话")


async def precheck_compose(session_id: str | None) -> None:
    """Enforce-mode gate before a paid submit. Shadow/off never refuse."""
    if billing_mode() != "enforce":
        return
    from db.base import get_db_session
    from db.models.session import Session

    async with get_db_session() as db:
        session = await db.get(Session, session_id or "")
        if session is None:
            raise BillingError("BILLING_SESSION_REQUIRED", "A billable session is required")
        account = await lock_balance(db, session.workspace_id)
        from billing.subscriptions import ensure_period_allowance
        await ensure_period_allowance(db, account, datetime.now(timezone.utc),
                                      legacy_partner_weekly=bool(getattr(session, "api_key_id", None)))
        from billing.creative_team import is_creative_team
        if account.balance <= 0 and not await is_creative_team(db, session.workspace_id):
            raise BillingError("INSUFFICIENT_CREDITS", "积分不足，请先充值后继续")


#: How long an unsettled job keeps holding credits. Generation and compose
#: finish in minutes; a job stuck longer must not lock a workspace forever.
HOLD_WINDOW = timedelta(hours=24)
#: Job states whose charge has either landed or will never come.
_NO_HOLD_STATUSES = ("completed", "failed", "cancelled", "transfer_failed")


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


async def workspace_in_flight(db, workspace_id: str, *, exclude_job_id: str | None = None) -> Decimal:
    """Credits of this workspace's paid jobs that were submitted but are not settled yet.

    Generation and compose are charged when the job finishes, minutes after
    submit, and the video skill submits every shot of a round at once. So
    the balance alone says nothing about what is already committed: 11-11 a
    workspace with 252 credits passed seven concurrent 72-credit submits.
    """
    from sqlalchemy import JSON, and_, or_, select, type_coerce

    from billing.credit_cap import IN_FLIGHT_JOB_KINDS, SETTLE_KEY_PREFIX
    from db.models.billing import UsageEvent
    from db.models.session import Session
    from db.models.video_job import VideoJob

    since = datetime.now(timezone.utc).replace(tzinfo=None) - HOLD_WINDOW
    # A new approval can reserve credits again on a motion parent created days ago.
    recent_motion_batch = and_(VideoJob.kind == "render", VideoJob.updated_at >= since,
                               type_coerce(VideoJob.request_data, JSON)["motion_batch"].as_string().is_not(None))
    jobs = (await db.execute(
        select(VideoJob).join(Session, Session.id == VideoJob.session_id).where(
            Session.workspace_id == workspace_id, or_(VideoJob.created_at >= since, recent_motion_batch),
            VideoJob.kind.in_(IN_FLIGHT_JOB_KINDS), VideoJob.status.not_in(_NO_HOLD_STATUSES))
    )).scalars().all()
    jobs = [job for job in jobs if job.id != exclude_job_id]
    if not jobs:
        return Decimal(0)
    keys = [SETTLE_KEY_PREFIX[job.kind] + job.id for job in jobs]
    settled = set((await db.execute(
        select(UsageEvent.idempotency_key).where(UsageEvent.idempotency_key.in_(keys)))).scalars().all())
    return sum((job_hold(job) for job in jobs if SETTLE_KEY_PREFIX[job.kind] + job.id not in settled), Decimal(0))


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
async def hold_for_submit(session_id: str | None, *,
                          credits: Decimal | None | Callable[[Any], Awaitable[Decimal]], step: str,
                          exclude_job_id: str | None = None, already_admitted: bool = False,
                          workspace_id: str | None = None) -> AsyncIterator[Any | None]:
    """Admit one paid submit only if the balance still covers it after everything in flight.

    Enforce mode only. Holds the workspace's balance row lock until the body
    has written (or priced) the job row, so concurrent submits of one
    workspace, in any process, are checked one after another and each sees
    the jobs admitted before it. ``credits`` None (no price known up front)
    only requires a positive balance, the old rule. ``already_admitted`` is
    an idempotent re-submit of an existing job: nothing new is bought.
    Batch callers may write their aggregate hold in the yielded transaction.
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
        from billing.subscriptions import ensure_period_allowance
        await ensure_period_allowance(db, account, datetime.now(timezone.utc), legacy_partner_weekly=legacy_partner_weekly)
        if callable(credits):
            # Batch callers compute only new reservations under the same lock as
            # single submits. A replay with zero new work needs no balance.
            credits = await credits(db)
            if credits == 0:
                yield db
                return
        need = Decimal(credits) if credits is not None and credits > 0 else Decimal(0)
        in_flight = await workspace_in_flight(db, workspace_id, exclude_job_id=exclude_job_id)
        from billing.creative_team import is_creative_team
        if await is_creative_team(db, workspace_id):
            yield db
            return
        if account.balance <= 0 or account.balance - in_flight < need:
            from billing.partner import is_partner_session

            ratio = video_ratio() if await is_partner_session(db, session_id, workspace_id=workspace_id) else Decimal(1)
            raise InsufficientMediaCredits(step=step, credits=credits / ratio if credits is not None else None,
                                           balance=account.balance / ratio, in_flight=in_flight / ratio)
        yield db


async def settle_compose(job, asset, *, width: int, height: int, duration_sec: float | None) -> Decimal | None:
    """Record (and in enforce, charge) one finished composition. Idempotent on job id."""
    if asset is None:
        return None
    from billing import footage
    if duration_sec is not None and await footage.is_footage_session(job.session_id):
        # 你拍我剪 is priced by the finished cut, not IMS minutes (billing/footage.py).
        price = footage.quote_compose(duration_sec)
        return await settle(key=f"compose:{job.id}", workspace_id=asset.workspace_id, user_id=job.user_id,
                            session_id=job.session_id, price=price, kind=USAGE_KIND, quantity_known=True,
                            tokens={"duration_sec": duration_sec, "tier": price.tier},
                            default_title="成片", title="成片")
    from billing.partner import quote_compose_for_session

    price = await quote_compose_for_session(job.session_id, width, height, duration_sec)
    unit = "seconds_billed" if "per_second" in price.snapshot else "minutes_billed"
    return await settle(key=f"compose:{job.id}", workspace_id=asset.workspace_id, user_id=job.user_id,
                        session_id=job.session_id, price=price, kind=USAGE_KIND, quantity_known=duration_sec is not None,
                        tokens={"duration_sec": duration_sec, unit: price.minutes_billed, "tier": price.tier},
                        default_title="视频合成")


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
                or ((per_second * Decimal(snapshot.get("multiplier", "1")) * quantity).quantize(PRECISION)
                    + Decimal((snapshot.get("inputs") or {}).get("fee", "0"))) * snapshot_ratio(snapshot) != amount):
            raise ValueError("Invalid stored video generation quote")
        cost = Decimal(snapshot["cost_credits"]) if snapshot.get("cost_credits") is not None else None
        price = MediaQuote(saved["model_id"], saved["tier"], quantity, amount, snapshot, cost)
    else:
        from billing.partner import quote_generation_for_session

        price = await quote_generation_for_session(job.session_id, model_id, resolution, duration_sec)
    return await settle(key=f"generate:{job.id}", workspace_id=asset.workspace_id, user_id=job.user_id,
                        session_id=job.session_id, price=price, kind=GENERATION_KIND,
                        quantity_known=bool(duration_sec and duration_sec > 0),
                        tokens={"duration_sec": duration_sec, "seconds_billed": price.minutes_billed, "resolution": resolution, "model": model_id},
                        default_title="视频生成")


async def settle_image(*, key: str, workspace_id: str, user_id: str, session_id: str | None,
                       model_id: str, count: int, tier: str | None = None) -> Decimal | None:
    """Record (and in enforce, charge) one image_gen call that stored ``count`` images.

    ``key`` must be stable per call (the tool-call part id): a retried call
    that stores the same images is one charge.
    """
    price = quote_image(model_id, count, tier=tier)
    return await settle(key=key, workspace_id=workspace_id, user_id=user_id, session_id=session_id, price=price,
                        kind=IMAGE_KIND, quantity_known=count > 0,
                        tokens={"images": count, "model": model_id, **({"tier": tier} if tier else {})},
                        default_title="图片生成")


async def settle_transcription(job, *, workspace_id: str, model_id: str, duration_sec: float | None) -> Decimal | None:
    """Record (and in enforce, charge) one completed transcription. Idempotent on job id."""
    price = quote_transcription(model_id, duration_sec)
    return await settle(key=f"transcribe:{job.id}", workspace_id=workspace_id, user_id=job.user_id,
                        session_id=job.session_id, price=price, kind=STT_KIND,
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
                 title: str | None = None) -> Decimal | None:
    """One ``usage_events`` row per key; ledger post only in enforce.

    Status: ``unreported`` when the billable quantity never arrived (visible,
    never free), ``unpriced`` when the size/model has no verified price,
    else ``charged`` (enforce) or ``shadow``. Returns credits for
    charged/shadow, None otherwise.
    """
    from db.base import get_db_session

    if billing_mode() == "off" or not workspace_id:
        return None
    async with get_db_session() as db:
        return await settle_locked(db, None, key=key, workspace_id=workspace_id, user_id=user_id,
                                   session_id=session_id, price=price, kind=kind, quantity_known=quantity_known,
                                   tokens=tokens, default_title=default_title, title=title)


async def settle_locked(db, account, *, key: str, workspace_id: str, user_id: str, session_id: str | None,
                        price: MediaQuote, kind: str, quantity_known: bool, tokens: dict[str, Any],
                        default_title: str, title: str | None = None) -> Decimal | None:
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
