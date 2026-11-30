#!/usr/bin/env python
"""Open the demo enterprises: one account each, five seat logins, a quota grant.

Demo branch only (see auth/demo_seats.py). Run inside the backend container,
from ``backend/``, with the server's environment so ``DATABASE_URL`` resolves:

    python scripts/demo_seed_enterprises.py \\
        --input /app/config/demo/enterprises.json \\
        --seats-file /app/config/demo/seats.json \\
        --credentials-out /app/config/demo/credentials.csv \\
        --admin obx-ops --quota 2000

``--input`` is a JSON list of ``{"enterprise_no", "merchant_name", "username"}``.
Re-running is safe: existing accounts and logins keep their passwords, the
quota grant is idempotent per enterprise, and only new logins are appended to
the credentials file. Passwords exist in plain text ONLY in that file.

``--subscription pro|max`` additionally grants a paid plan ending on
``--expires``. That is what unlocks cloud desktops, and on a deployment with
per-desktop routing it PROVISIONS (buys) one desktop per enterprise — leave it
off unless that spend is intended.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

# No look-alike characters: these get read off a printed sheet.
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def _password() -> str:
    body = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    return f"Bh{body}"  # mixed case + digits satisfies the strength check


def _request():
    from starlette.requests import Request

    return Request({"type": "http", "method": "POST", "path": "/", "headers": [],
                    "client": ("127.0.0.1", 0), "query_string": b""})


async def _seed(args) -> int:
    from sqlalchemy import update

    from auth.password import hash_password
    from billing.admin import CreditGrant, SubscriptionChange, SubscriptionGrant, manage_billing
    from core.identifier import generate_id
    from db.base import get_db_session
    from db.models.workspace import Workspace
    from db.repository.user_repo import PgUserRepo

    repo = PgUserRepo()
    admin = await repo.get_by_username(args.admin)
    if admin is None or admin.get("role") != "admin":
        raise SystemExit(f"--admin must be an existing admin account: {args.admin}")

    wanted = json.loads(Path(args.input).read_text(encoding="utf-8"))
    seats_path = Path(args.seats_file)
    known = {}
    if seats_path.exists():
        known = {e["username"]: e for e in json.loads(seats_path.read_text(encoding="utf-8")).get("enterprises", [])}
    expires = datetime.fromisoformat(args.expires).replace(tzinfo=timezone.utc)
    issued: list[dict] = []

    for item in wanted:
        username = item["username"]
        enterprise = known.get(username) or {"username": username, "logins": []}
        enterprise.update(
            enterprise_no=item["enterprise_no"], merchant_name=item["merchant_name"],
            seats_total=args.seats, seat_expires_at=args.expires,
        )
        have = {row["seat"] for row in enterprise["logins"]}
        fresh: dict[int, str] = {}
        for seat in range(1, args.seats + 1):
            if seat in have:
                continue
            login = f"{username}-{seat}"
            fresh[seat] = _password()
            enterprise["logins"].append({"login": login, "seat": seat, "password_hash": hash_password(fresh[seat])})
            issued.append({"enterprise_no": item["enterprise_no"], "merchant_name": item["merchant_name"],
                           "seat": seat, "login": login, "password": fresh[seat]})
        enterprise["logins"].sort(key=lambda row: row["seat"])

        user = await repo.get_by_username(username)
        if user is None:
            # The account's own password is never handed out: every sign-in goes
            # through a seat login (<account>-1 … <account>-5; seat 1 is the main one).
            user = await repo.create(id=generate_id(), username=username,
                                     password_hash=hash_password(secrets.token_urlsafe(24)))
        workspace_id = user["default_workspace_id"]
        async with get_db_session() as db:
            await db.execute(update(Workspace).where(Workspace.id == workspace_id)
                             .values(name=item["merchant_name"][:120]))

        if args.quota:
            await manage_billing(
                workspace_id, admin["id"], "grant_credits",
                CreditGrant(request_key=f"demo-quota-{username}", reason="专家组演示：企业额度",
                            credits=str(args.quota)),
                _request(),
            )
        if args.subscription:
            granted = await manage_billing(
                workspace_id, admin["id"], "grant_subscription",
                SubscriptionGrant(request_key=f"demo-seat-{username}", reason="专家组演示：席位开通",
                                  plan_id=args.subscription, cycle="yearly"),
                _request(),
            )
            term = granted["subscription"]
            if not granted["replayed"]:
                await manage_billing(
                    workspace_id, admin["id"], "change_subscription",
                    SubscriptionChange(request_key=f"demo-seat-end-{username}", reason="专家组演示：席位到期日",
                                       expected_revision=term["revision"], plan_id=args.subscription,
                                       ends_at=expires),
                    _request(), subscription_id=term["id"],
                )
        known[username] = enterprise
        print(f"ok  {item['enterprise_no']}  {username}  {item['merchant_name']}  workspace={workspace_id}")

    seats_path.parent.mkdir(parents=True, exist_ok=True)
    seats_path.write_text(json.dumps({"enterprises": list(known.values())}, ensure_ascii=False, indent=2),
                          encoding="utf-8")
    if issued:
        out = Path(args.credentials_out)
        new_file = not out.exists()
        with out.open("a", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            if new_file:
                writer.writerow(["企业编号", "商家名", "席位", "登录名", "初始密码"])
            for row in issued:
                writer.writerow([row["enterprise_no"], row["merchant_name"], row["seat"], row["login"], row["password"]])
        print(f"{len(issued)} 个登录已写入 {out}")
    return 0


async def _main(args) -> int:
    from core.config import get_config
    from db.base import close_engine, init_engine

    config = get_config()
    init_engine(config.database_url, config.db_pool_size, config.db_pool_overflow)
    try:
        return await _seed(args)
    finally:
        await close_engine()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", required=True)
    parser.add_argument("--seats-file", required=True)
    parser.add_argument("--credentials-out", required=True)
    parser.add_argument("--admin", required=True, help="existing admin username recorded as the grant's actor")
    parser.add_argument("--seats", type=int, default=5)
    parser.add_argument("--expires", default="2027-12-01", help="seat expiry date, YYYY-MM-DD")
    parser.add_argument("--quota", type=int, default=0, help="quota (credits) granted once per enterprise")
    parser.add_argument("--subscription", choices=["pro", "max"], default=None)
    return asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
