"""Demo-only enterprise seats (branch demo/expert-panel-20261130, never merged to main).

An enterprise is ONE ordinary user account. Its five "seats" are five login
names that all sign in as that same user, so conversations, files, the
library and the quota are shared with no team feature involved. Which seat
signed in is only a label the browser keeps for display.

Everything lives in one JSON file (``DEMO_SEATS_FILE``) written by
``scripts/demo_seed_enterprises.py`` — deliberately not a table, so this
branch adds no Alembic revision the main line would not know about.

    {"enterprises": [{
        "enterprise_no": "QY2026001", "merchant_name": "…", "username": "qy001",
        "seats_total": 5, "seat_expires_at": "2027-12-01",
        "logins": [{"login": "qy001-1", "seat": 1, "password_hash": "…"}, …]
    }]}
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

_cache: tuple[float, dict] | None = None


@dataclass(frozen=True)
class SeatLogin:
    username: str  # the enterprise's real account
    login: str
    seat: int
    password_hash: str
    enterprise: dict


def _path() -> Path | None:
    raw = os.environ.get("DEMO_SEATS_FILE", "").strip()
    return Path(raw) if raw else None


def _load() -> dict:
    """The parsed file, re-read when it changes on disk; empty when unset or unreadable."""
    global _cache
    path = _path()
    if path is None:
        return {}
    try:
        mtime = path.stat().st_mtime
        if _cache and _cache[0] == mtime:
            return _cache[1]
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    _cache = (mtime, data if isinstance(data, dict) else {})
    return _cache[1]


def _public(enterprise: dict, seat: int | None = None, login: str | None = None) -> dict:
    out = {
        "enterprise_no": enterprise.get("enterprise_no"),
        "merchant_name": enterprise.get("merchant_name"),
        "seats_total": enterprise.get("seats_total", 5),
        "seat_expires_at": enterprise.get("seat_expires_at"),
    }
    if seat is not None:
        out["seat"] = seat
        out["login"] = login
    return out


def resolve_login(account: str) -> SeatLogin | None:
    """The seat a typed login name belongs to, or None for an ordinary account."""
    wanted = account.strip().lower()
    if not wanted:
        return None
    for enterprise in _load().get("enterprises", []):
        for row in enterprise.get("logins", []):
            if str(row.get("login", "")).lower() == wanted:
                return SeatLogin(
                    username=enterprise["username"],
                    login=row["login"],
                    seat=int(row.get("seat", 1)),
                    password_hash=row.get("password_hash", ""),
                    enterprise=enterprise,
                )
    return None


def for_username(username: str | None) -> dict | None:
    """Enterprise facts for a signed-in account (no seat: the token does not carry one)."""
    if not username:
        return None
    for enterprise in _load().get("enterprises", []):
        if enterprise.get("username") == username:
            return _public(enterprise)
    return None


def for_seat(seat: SeatLogin) -> dict:
    return _public(seat.enterprise, seat.seat, seat.login)
