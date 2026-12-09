#!/usr/bin/env python
"""Print what the model was sent for one checkpointed request, rebuilt from storage.

Read-only. Run from ``backend/`` with the environment the server uses, so
``DATABASE_URL`` resolves:

    uv run python scripts/show_model_request.py <session_id> <request_id>

The request id is the ``request_id`` of one of the session's
``model.requested`` events. The output is JSON: the system prompt, the
messages and the tool definitions as the provider received them. ``missing``
lists the digests of bodies that were never stored (recalled memory) or were
pruned after ``model_request_retention_days``; ``exact`` is true only when
nothing is missing and the rebuild hashes to the digest the request recorded.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


async def show(session_id: str, request_id: str) -> dict:
    """The rebuilt request as printed; the database engine must be initialized."""
    from sqlalchemy import select

    from agent.context.request_messages import reconstruct_model_request
    from db.base import get_db_session
    from db.models.session import Session

    async with get_db_session(read_only=True) as db:
        user_id = await db.scalar(select(Session.user_id).where(Session.id == session_id))
    if user_id is None:
        raise SystemExit(f"session not found: {session_id}")
    try:
        rebuilt = await reconstruct_model_request(session_id, request_id, user_id=user_id)
    except LookupError as exc:
        raise SystemExit(str(exc)) from None
    return {"session_id": session_id, "request_id": request_id, "exact": rebuilt.exact,
            "missing": list(rebuilt.missing), "system": rebuilt.system,
            "tools": rebuilt.tool_definitions, "messages": rebuilt.messages}


async def _main(args) -> int:
    from core.config import get_config
    from db.base import close_engine, init_engine

    config = get_config()
    init_engine(config.database_url, config.db_pool_size, config.db_pool_overflow)
    try:
        print(json.dumps(await show(args.session_id, args.request_id), ensure_ascii=False, indent=2))
    finally:
        await close_engine()
    return 0


def main() -> int:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("session_id")
    parser.add_argument("request_id", help="request_id of a model.requested event")
    return asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
