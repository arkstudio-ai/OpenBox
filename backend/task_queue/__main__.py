"""Operator commands for installation, execution, and local task verification."""

import argparse
import asyncio
import json
import logging
from dataclasses import asdict
from uuid import UUID

from .config import TaskQueueSettings
from .registry import load_registry
from .service import TaskService
from .worker import initialize, run_worker


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m task_queue")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Initialize the task storage schema")
    worker = commands.add_parser("worker", help="Run a standalone consumer")
    worker.add_argument(
        "--queue", action="append", help="Listen to this queue; may be repeated"
    )
    concurrency = commands.add_parser(
        "queue-limit", help="Read or change a live queue concurrency limit"
    )
    concurrency.add_argument("queue")
    concurrency.add_argument("limit", nargs="?", type=int)

    submit = commands.add_parser("submit", help="Submit a registered task")
    submit.add_argument("task_type")
    submit.add_argument("--workspace", required=True)
    submit.add_argument("--key", required=True)
    submit.add_argument("--payload", type=json.loads, required=True)
    submit.add_argument("--business-id")
    for command in ("status", "cancel"):
        sub = commands.add_parser(command)
        sub.add_argument("task_id", type=UUID)
        sub.add_argument("--workspace", required=True)
    return parser


async def _producer_command(
    settings: TaskQueueSettings, args: argparse.Namespace
) -> dict:
    async with TaskService(settings, load_registry(settings.modules)) as tasks:
        if args.command == "queue-limit":
            limit = await tasks.queue_concurrency(args.queue, limit=args.limit)
            return {"queue": args.queue, "concurrency": limit}
        if args.command == "submit":
            task_id = await tasks.submit(
                args.task_type,
                args.payload,
                workspace_id=args.workspace,
                idempotency_key=args.key,
                business_id=args.business_id,
            )
            return {"task_id": task_id}
        if args.command == "cancel":
            await tasks.cancel(args.task_id, workspace_id=args.workspace)
            return {"task_id": args.task_id, "status": "cancelled"}
        return asdict(await tasks.status(args.task_id, workspace_id=args.workspace))


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    parser = _parser()
    args = parser.parse_args()
    try:
        settings = TaskQueueSettings.from_env()
        if args.command == "init":
            initialize(settings)
        elif args.command == "worker":
            run_worker(settings, load_registry(settings.modules), args.queue)
        else:
            print(
                json.dumps(asyncio.run(_producer_command(settings, args)), default=str)
            )
    except (LookupError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
