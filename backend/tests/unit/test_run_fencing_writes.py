"""A revoked run cannot commit chat, session or provider state, recording on or off.

Ported from the retired recorder-only checks: the
same writes are now refused by question.runtime, for superseded runs and for
runs whose lease was recovered in this process.
"""
import hashlib
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select

import db.base as database
from db.models.file_asset import FileAsset
from db.models.internal_part import InternalPart
from db.models.message import Message
from db.models.part import Part
from db.models.session import Session
from db.models.video_job import VideoJob
from models.message import TextPart, ToolPartData, ToolStatus
from question import runtime
from tests.support import runs
from session.internal_parts import (
    PROVIDER_TRANSCRIPT_KIND,
    TOOL_REVEAL_KIND,
    ProviderCapabilityBinding,
    ToolRevealEvent,
    commit_tool_reveals,
    save_internal_part,
)
from session.session import (
    create_assistant_message,
    create_user_message,
    save_part,
    update_message_info,
    update_part_data,
    update_session,
)
from tests.unit.test_durable_questions import read, state  # noqa: F401
from tests.unit.test_run_fencing_api import acting_as, expire_lease, recording  # noqa: F401

WRITES = ("save_part", "create_assistant_message", "update_message_info", "update_part_data",
          "update_session", "save_internal_part", "commit_tool_reveals")
BINDING = ProviderCapabilityBinding(provider="openai", endpoint="https://api.example.test/v1",
                                    account_id="acct", api_version="2026-08-01", model="gpt-test",
                                    dialect="responses", beta_headers=("tools-v2",))


async def _owned_turn():
    """A live run that already wrote its assistant message and a capability_search result."""
    prompt = await create_user_message("s1", "Find the right tool", user_id="u1")
    ticket = await runs.start_run("s1", "u1")
    with acting_as(ticket):
        assistant = await create_assistant_message("s1", prompt.id, user_id="u1")
        search = ToolPartData(tool="capability_search", status=ToolStatus.COMPLETED, input={"query": "read"},
                              output="read", call_id="search", session_id="s1", message_id=assistant.id)
        await save_part(search, is_new=True, user_id="u1")
    return ticket, assistant, search


async def _count(model, *conditions) -> int:
    async with database.get_db_session() as db:
        return await db.scalar(select(func.count()).select_from(model).where(*conditions))


def _write(kind: str, assistant, search, marker: str):
    """One write as the bound run, and a probe telling whether it committed."""
    if kind == "save_part":
        part = TextPart(text=marker, session_id="s1", message_id=assistant.id)

        async def probe():
            return await read(Part, part.id) is not None
        return lambda: save_part(part, is_new=True, user_id="u1"), probe
    if kind == "create_assistant_message":
        async def probe():
            return await _count(Message, Message.session_id == "s1", Message.agent == marker) == 1
        return lambda: create_assistant_message("s1", assistant.parent_id, agent=marker, user_id="u1"), probe
    if kind == "update_message_info":
        info = assistant.model_copy(update={"error": {"message": marker}})

        async def probe():
            return (await read(Message, assistant.id)).error == {"message": marker}
        return lambda: update_message_info(info, user_id="u1"), probe
    if kind == "update_part_data":
        data = {**search.model_dump(), "title": marker}

        async def probe():
            return (await read(Part, search.id)).data.get("title") == marker
        return lambda: update_part_data(search.id, data, user_id="u1"), probe
    if kind == "update_session":
        async def probe():
            return (await read(Session, "s1")).title == marker
        return lambda: update_session("s1", user_id="u1", title=marker), probe
    if kind == "save_internal_part":
        async def probe():
            return await _count(InternalPart, InternalPart.response_chain_id == marker) == 1
        return lambda: save_internal_part(
            session_id="s1", user_id="u1", message_id=assistant.id, kind=PROVIDER_TRANSCRIPT_KIND,
            data={"type": "search_result", "marker": marker}, binding=BINDING,
            response_chain_id=marker, stream_seq=1), probe
    reveal = ToolRevealEvent(
        session_id="s1", user_id="u1", message_id=assistant.id, origin_part_id=search.id, agent_id="build",
        canonical_tool_id=f"read-{marker}", schema_digest=hashlib.sha256(marker.encode()).hexdigest(),
        catalog_generation="generation-1", evidence_source="portable", stream_seq=1)

    async def probe():
        async with database.get_db_session() as db:
            rows = (await db.scalars(select(InternalPart).where(InternalPart.kind == TOOL_REVEAL_KIND))).all()
        return any(json.dumps(row.data).find(f"read-{marker}") >= 0 for row in rows)
    return lambda: commit_tool_reveals([reveal]), probe


@pytest.mark.parametrize("revocation", ["superseded", "lease_lost"])
@pytest.mark.parametrize("kind", WRITES)
async def test_revoked_run_cannot_commit_chat_session_or_provider_state(state, recording, kind, revocation):
    ticket, assistant, search = await _owned_turn()
    action, probe = _write(kind, assistant, search, "while-owned")
    with acting_as(ticket):
        await action()
    assert await probe()

    if revocation == "superseded":
        await create_user_message("s1", "New requirements", user_id="u1")
    else:
        await expire_lease()
        await runs.recover_expired()
    action, probe = _write(kind, assistant, search, "after-revocation")
    with acting_as(ticket), pytest.raises(runtime.RunRevoked) as refused:
        await action()
    assert refused.value.reason == revocation
    assert not await probe()


async def _finished_video(key: str, *, final_clip=False) -> VideoJob:
    asset_id, job_id = uuid4().hex, uuid4().hex
    async with database.get_db_session() as db:
        db.add(FileAsset(id=asset_id, user_id="u1", workspace_id="w1", session_id="s1", name=f"{key}.mp4",
                         oss_key=f"assets/u1/{asset_id}/{key}.mp4", mime="video/mp4", size=16, status="ready", source="agent",
                         created_at=runtime.now()))
        await db.flush()
        job = VideoJob(id=job_id, user_id="u1", session_id="s1", kind="segment", idempotency_key=key,
                       status="completed", model="fixture", attempt=1, request_data={"final_clip": True} if final_clip else {}, result_data={},
                       output_asset_id=asset_id, created_at=runtime.now(), updated_at=runtime.now())
        db.add(job)
    return job


async def _attached(asset_id: str) -> bool:
    async with database.get_db_session() as db:
        parts = (await db.scalars(select(Part).where(Part.session_id == "s1", Part.type == "file"))).all()
    return any(part.data.get("asset_id") == asset_id for part in parts)


async def test_detached_video_finalization_attaches_after_finish_but_not_after_supersession(
        state, recording, monkeypatch):
    from video.tools import production as video_production
    from tool.framework.tool import ToolContext
    prompt = await create_user_message("s1", "Make a clip", user_id="u1")
    ticket = await runs.start_run("s1", "u1")
    with acting_as(ticket):
        assistant = await create_assistant_message("s1", prompt.id, user_id="u1")
    ctx = ToolContext(session_id="s1", user_id="u1", workspace_id="w1", message_id=assistant.id)
    await runs.finish_run(ticket, completed=True)

    # The finalization task inherited the run's identity and outlives the run.
    finished = await _finished_video("after-finish")
    with acting_as(ticket):
        assert await video_production._attach_completed(finished, ctx)
    assert await _attached(finished.output_asset_id)

    retry = await create_user_message("s1", "A different clip", user_id="u1")
    late = await _finished_video("after-supersession")
    with acting_as(ticket), pytest.raises(runtime.RunRevoked):
        await video_production._attach_completed(late, ctx)
    assert not await _attached(late.output_asset_id)

    # The refused attach leaves no claim behind: the run that owns the new turn
    # can still put the finished video into its own reply.
    current = await runs.start_run("s1", "u1")
    with acting_as(current):
        reply = await create_assistant_message("s1", retry.id, user_id="u1")
        owner_ctx = ToolContext(session_id="s1", user_id="u1", workspace_id="w1", message_id=reply.id)
        assert await video_production._attach_completed(await read(VideoJob, late.id), owner_ctx)
    assert await _attached(late.output_asset_id)
    assert (await read(VideoJob, late.id)).attached_message_id == reply.id
    await runs.finish_run(current, completed=True)


async def test_standalone_await_and_concurrent_attach_share_one_final_card_per_user_turn(state, monkeypatch):
    import asyncio
    from dataclasses import replace
    from video.tools import production as vp
    from tool.framework.tool import ToolContext
    from assets.exposure import deliverable_asset_ids
    job = await _finished_video("standalone", final_clip=True)
    prompt = await create_user_message("s1", "One finished clip", user_id="u1")
    msg = await create_assistant_message("s1", prompt.id, user_id="u1")
    ctx = ToolContext(session_id="s1", user_id="u1", workspace_id="w1", message_id=msg.id)
    monkeypatch.setattr("video.ready.wait_for_ready", AsyncMock(return_value=[job]))
    assert await deliverable_asset_ids("u1", "s1") == (job.output_asset_id,)
    result = await vp.execute_generate(vp.VideoGenerateArgs(action="await_ready", job_id=job.id), ctx)
    assert result.metadata["jobs"][0]["delivery"] == "final_card_shown", result.output
    retry = await create_assistant_message("s1", prompt.id, user_id="u1")
    attach = vp.VideoGenerateArgs(action="attach", asset_id=job.output_asset_id)
    async def retry_attach(message):
        return await vp.execute_generate(attach, replace(ctx, message_id=message.id))
    for receipt in await asyncio.gather(retry_attach(retry), retry_attach(msg)):
        assert receipt.metadata["delivery"] == "final_card_shown", receipt.output
    async def roles():
        async with database.get_db_session() as db:
            parts = (await db.scalars(select(Part).where(Part.session_id == "s1", Part.type == "file"))).all()
            return sorted((p.data["relation"]["role"], p.data["relation"]["kind"]) for p in parts)
    assert await roles() == [("final", "video_final")]
    assert await deliverable_asset_ids("u1", "s1") == ()
    await create_user_message("s1", "17 加 25 等于多少", user_id="u1")
    assert await deliverable_asset_ids("u1", "s1") == ()
    later = await create_user_message("s1", "Show that clip again", user_id="u1")
    new = await create_assistant_message("s1", later.id, user_id="u1")
    await asyncio.gather(retry_attach(new), retry_attach(new))
    assert await roles() == [("final", "video_final")] * 2
    source = await _finished_video("overlay-source")
    assert await vp._attach_completed(source, replace(ctx, message_id=new.id))
    assert ("intermediate", "video_segment") in await roles()
    assert await deliverable_asset_ids("u1", "s1") == (source.output_asset_id,)


async def test_postgres_reveal_reads_proceed_while_session_is_write_locked(state):
    import asyncio
    from session.internal_parts import commit_tool_reveal, get_valid_revealed_ids
    from tests.unit.test_run_fencing_api import supersede_elsewhere
    from tests.unit.test_tool_exposure_state import _event, _digest

    if database.get_engine().dialect.name != "postgresql":
        pytest.skip("Independent session row lock requires PostgreSQL")
    ticket, message, tool = await _owned_turn()
    scope = dict(session_id="s1", user_id="u1", agent_id="build", catalog_generation="generation-1",
                 schema_digests={"read": _digest("schema:read")})
    with acting_as(ticket):
        await commit_tool_reveal(_event("u1", "s1", message.id, tool.id, "read"))
        async with database.get_db_session() as writer:
            await writer.execute(select(Session.id).where(Session.id == "s1").with_for_update())
            # Each reader uses a separate connection. All must finish before the writer releases its lock.
            for options, expected in (
                ({}, {"read"}),
                ({"source_turn_id": message.parent_id}, {"read"}),
                ({"catalogue_availability": "stale"}, {"read"}),
                ({"catalogue_availability": "unavailable"}, set()),
            ):
                assert await asyncio.wait_for(get_valid_revealed_ids(**scope, **options), timeout=5) == expected

        changed = {**scope, "schema_digests": {"read": _digest("changed")}}
        assert not await get_valid_revealed_ids(**changed)
        assert not await get_valid_revealed_ids(**scope)
        await supersede_elsewhere()
        with pytest.raises(runtime.RunRevoked, match="superseded"):
            await get_valid_revealed_ids(**scope)


async def test_reveal_cleanup_rechecks_generation_after_snapshot(state, monkeypatch):
    import asyncio
    from session import internal_parts
    from tests.unit.test_tool_exposure_state import _event, _digest

    _, message, tool = await _owned_turn()
    await internal_parts.commit_tool_reveal(_event("u1", "s1", message.id, tool.id, "read"))
    scope = dict(session_id="s1", user_id="u1", agent_id="build", catalog_generation="generation-1",
                 schema_digests={})
    observed = asyncio.Event()
    release = asyncio.Event()
    read_projection = internal_parts._read_reveal_projection

    async def pause_before_cleanup(*args):
        result = await read_projection(*args)
        assert result is None
        observed.set()
        await release.wait()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(internal_parts, "_read_reveal_projection", pause_before_cleanup)
        cleanup = asyncio.create_task(internal_parts.get_valid_revealed_ids(**scope))
        try:
            await asyncio.wait_for(observed.wait(), 5)
            await internal_parts.commit_tool_reveal(
                _event("u1", "s1", message.id, tool.id, "read", generation="generation-2", stream_seq=2))
        finally:
            release.set()
        assert not await cleanup
    scope.update(catalog_generation="generation-2", schema_digests={"read": _digest("schema:read")})
    assert await internal_parts.get_valid_revealed_ids(**scope) == {"read"}


async def test_final_parts_roll_back_together_and_publish_only_after_commit(state, monkeypatch):
    from db.models.agent_event import AgentEvent
    from models.message import ReasoningPart
    from session.session import save_parts

    ticket, message, _ = await _owned_turn()
    reasoning = ReasoningPart(text="prefix", session_id="s1", message_id=message.id)
    text = TextPart(text="draft", session_id="s1", message_id=message.id)
    with acting_as(ticket):
        await save_parts((reasoning, text), user_id="u1", is_new=True)
        before = await _count(AgentEvent, AgentEvent.session_id == "s1")
        published = []
        from bus import bus
        from bus.events import PART_UPDATED
        monkeypatch.setattr(bus, "publish", lambda topic, payload: published.append(payload["part"]["id"])
                            if topic == PART_UPDATED else None)
        reasoning.text, text.text = "full reasoning", "final answer"
        with pytest.raises(LookupError, match="part not found"):
            await save_parts((reasoning, text.model_copy(update={"id": "missing"})), user_id="u1")
        assert (await read(Part, reasoning.id)).data["text"] == "prefix"
        assert await _count(AgentEvent, AgentEvent.session_id == "s1") == before
        assert not published
        await save_parts((reasoning, text), user_id="u1")
        assert (await read(Part, reasoning.id)).data["text"] == "full reasoning"
        assert (await read(Part, text.id)).data["text"] == "final answer"
        assert await _count(AgentEvent, AgentEvent.session_id == "s1") == before + 2
        assert published == [reasoning.id, text.id]


async def test_failed_card_write_rolls_back_job_claim_and_can_retry(state, monkeypatch):
    from video.tools import production as vp
    from tool.framework.tool import ToolContext
    job = await _finished_video("retry-final", final_clip=True)
    prompt = await create_user_message("s1", "Make a clip", user_id="u1")
    msg = await create_assistant_message("s1", prompt.id, user_id="u1")
    ctx = ToolContext(session_id="s1", user_id="u1", workspace_id="w1", message_id=msg.id)
    with monkeypatch.context() as patch:
        patch.setattr("session.session.save_part_locked", AsyncMock(side_effect=RuntimeError("interrupted")))
        assert not await vp._attach_completed(job, ctx)
    assert (await read(VideoJob, job.id)).attached_message_id is None
    assert not await _attached(job.output_asset_id)
    assert await vp._attach_completed(job, ctx)
    assert await _attached(job.output_asset_id)


async def test_delivered_final_video_stays_out_of_pending_assets_across_turns(state):
    from assets.exposure import deliverable_asset_ids
    from models.message import FilePart, FileRelation

    async with database.get_db_session() as db:
        for asset_id in ("shown-clip", "pending-clip"):
            db.add(FileAsset(id=asset_id, user_id="u1", workspace_id="w1", session_id="s1",
                             name=f"{asset_id}.mp4", oss_key=f"assets/u1/{asset_id}.mp4",
                             mime="video/mp4", size=16, status="ready", source="agent",
                             created_at=runtime.now()))
    assert set(await deliverable_asset_ids("u1", "s1")) == {"shown-clip", "pending-clip"}
    prompt = await create_user_message("s1", "Make a clip", user_id="u1")
    reply = await create_assistant_message("s1", prompt.id, user_id="u1")
    await save_part(FilePart(message_id=reply.id, session_id="s1", asset_id="shown-clip",
                             relation=FileRelation(kind="video_final", role="final")),
                    is_new=True, user_id="u1")
    assert await deliverable_asset_ids("u1", "s1") == ("pending-clip",)
    await create_user_message("s1", "Start a new topic", user_id="u1")
    assert await deliverable_asset_ids("u1", "s1") == ("pending-clip",)
