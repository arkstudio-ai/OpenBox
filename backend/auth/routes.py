"""Authentication API routes — register, login, refresh, logout, ticket."""
import re
import hashlib as _hashlib
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request, Response, Depends
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from auth.jwt import create_access_token, create_refresh_token, decode_refresh_token, init_auth
from auth.password import hash_password, verify_password, validate_password_strength
from auth.ticket import create_ticket
from auth.middleware import get_current_user
from auth.workspace import get_workspace
from core.identifier import generate_id
from core.log import create_logger
from db.repository.user_repo import PgUserRepo
from db.repository.preference_repo import PgPreferenceRepo

log = create_logger("auth.routes")

router = APIRouter(prefix="/api/auth", tags=["Auth"])

_user_repo = PgUserRepo()
_pref_repo = PgPreferenceRepo()
_cache = None  # Set by init


def init_auth_routes(cache):
    global _cache
    _cache = cache


# ── Request/Response models ──

class RegisterRequest(BaseModel):
    #: Optional for an e-mail sign-up (``core/client_region.py``): the account
    #: name is then derived from the address.
    username: str | None = None
    password: str
    email: str | None = None

class LoginRequest(BaseModel):
    #: The account name, or the e-mail address the account was registered with.
    username: str
    password: str

class ExtensionAuthRequest(BaseModel):
    refresh_token: str

class LogtoExchangeRequest(BaseModel):
    code: str
    code_verifier: str
    redirect_uri: str | None = None

class LogtoIdTokenRequest(BaseModel):
    id_token: str

class TicketBody(BaseModel):
    #: "voice" tickets open only /ws/assistant/voice; plain ones never open it.
    audience: Literal["voice"] | None = None

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: dict
    mobile_session_id: str | None = None
    ui_mode: str | None = None

class PreferencesUpdate(BaseModel):
    theme: str | None = None
    default_model: str | None = None
    image_generation_provider: Literal["default", "runninghub"] | None = None
    default_agent: str | None = None
    default_variant: str | None = None
    sidebar_open: bool | None = None
    right_panel_open: bool | None = None
    bottom_panel_height: int | None = None
    extra: dict | None = None
    #: Mobile onboarding progress (`guide_key → true`, plus `industry`). Stored
    #: under ``extra["onboarding"]`` and merged key-by-key server-side; an
    #: explicit ``{}`` clears it (settings → replay the tour).
    onboarding: dict | None = None
    #: Interface language (``zh-CN`` / ``en-US`` / ``vi-VN``), stored as ``extra["ui_language"]``
    #: (docs/LIGHT_MODE_I18N_PLAN.md §2.1); pushes, autopilot and voice read it when no request is in hand.
    ui_language: Literal["zh-CN", "en-US", "vi-VN"] | None = None


# ── Rate limiting helper ──

async def _check_rate_limit(key: str, limit: int, window: int):
    if _cache is None:
        return
    count = await _cache.incr(f"rl:{key}", ttl=window)
    if count > limit:
        raise HTTPException(status_code=429, detail="Too many requests")


# ── Routes ──

def _blacklist_key(token: str) -> str:
    """Cache key identifying one refresh token.

    A hash of the whole token, never a prefix. Every JWT this service issues
    opens with the same base64 header — `token[:32]` was that header verbatim,
    identical for every token of every user. Blacklisting one therefore
    blacklisted all of them: a single logout silently signed the whole
    deployment out and kept it that way until the entry expired.
    """
    return f"jwt_bl:{_hashlib.sha256(token.encode()).hexdigest()}"


async def _revoke_refresh_cookie(request: Request, response: Response) -> None:
    """Revoke the current refresh token and expire its browser cookie."""
    refresh_token = request.cookies.get("refresh_token")
    if refresh_token:
        payload = decode_refresh_token(refresh_token)
        if payload:
            if payload.get("client") == "mobile":
                from auth.mobile import revoke_session
                await revoke_session(payload["sub"], payload.get("sid"))
            import time
            exp = payload.get("exp", 0)
            ttl = max(int(exp - time.time()), 1)
            if _cache:
                await _cache.set(_blacklist_key(refresh_token), "1", ttl=ttl)

    response.delete_cookie("refresh_token", path="/api/auth")


_EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s.]{2,24}")


async def _username_for(email: str) -> str:
    """An account name for an e-mail sign-up: the local part, made unique."""
    import secrets
    base = re.sub(r"[^A-Za-z0-9_.-]", "", email.split("@", 1)[0])[:24] or "user"
    candidate = base
    for _ in range(8):
        if not await _user_repo.get_by_username(candidate):
            return candidate
        candidate = f"{base}-{secrets.token_hex(2)}"
    return f"{base}-{secrets.token_hex(6)}"


def _coded_error(status: int, code: str, message: str) -> HTTPException:
    """A refusal both clients can turn into their own copy.

    `errors.json` on web and mobile has carried `AUTH_INVALID_CREDENTIALS` and
    `AUTH_USER_EXISTS` all along, but nothing ever emitted them: a bare string
    `detail` leaves the clients falling back to the status, so a wrong password
    came out as "Your session expired. Please sign in again." — which is not
    what happened and not what the person should do about it. Same shape as
    `auth.quota._quota_error`.
    """
    return HTTPException(
        status_code=status,
        detail={"code": code, "message": message},
        headers={"X-Error-Code": code},
    )



@router.post("/register", response_model=TokenResponse)
async def register(body: RegisterRequest, request: Request, response: Response):
    from core.config import get_config
    if not getattr(get_config(), "registration_enabled", True):
        raise _coded_error(403, "AUTH_REGISTRATION_DISABLED", "Registration is disabled on this site")
    # Validate password
    err = validate_password_strength(body.password)
    if err:
        raise HTTPException(status_code=400, detail=err)

    from core import client_region
    ip = client_region.client_ip(request) or (request.client.host if request.client else "unknown")
    email = (body.email or "").strip().lower() or None
    username = (body.username or "").strip()
    if client_region.enabled():
        # Nothing confirms the address, and each new workspace is given
        # credits: bound how many accounts one caller can open.
        await _check_rate_limit(f"register:{ip}", limit=5, window=3600)
        if not email:
            raise _coded_error(400, "AUTH_EMAIL_REQUIRED", "An e-mail address is required")
    if email:
        if not _EMAIL.fullmatch(email):
            raise _coded_error(400, "AUTH_EMAIL_INVALID", "Enter a valid e-mail address")
        if await _user_repo.get_by_email(email):
            raise _coded_error(409, "AUTH_EMAIL_EXISTS", "This e-mail address already has an account")
    if not username:
        if not email:
            raise HTTPException(status_code=400, detail="username is required")
        username = await _username_for(email)
    elif await _user_repo.get_by_username(username):
        # Check username taken
        raise _coded_error(409, "AUTH_USER_EXISTS", "Username already taken")

    # Create user
    user_id = generate_id()
    hashed = hash_password(body.password)
    from light.mode import NEW_USER_MODE

    created = await _user_repo.create(
        id=user_id, username=username, password_hash=hashed, email=email, ui_mode=NEW_USER_MODE,
    )
    from billing.signup_gift import grant_signup_gift_safely
    await grant_signup_gift_safely(created.get("default_workspace_id"), user_id)
    from light.first_video import offer as offer_first_video
    await offer_first_video(user_id)

    # Issue tokens only after creating the exclusive mobile lease.
    from auth.mobile import login_claims
    claims = await login_claims(request, user_id)
    access = create_access_token(user_id, session_claims=claims)
    refresh = create_refresh_token(user_id, session_claims=claims)
    response.set_cookie(
        key="refresh_token", value=refresh, httponly=True, secure=False,
        samesite="lax", max_age=7 * 24 * 3600, path="/api/auth",
    )

    user = await _user_repo.get(user_id)
    from audit import record
    await record(
        user_id,
        user.get("default_workspace_id"),
        "auth.register",
        "user",
        user_id,
        None,
        request,
    )
    return TokenResponse(access_token=access, user=_safe_user(user), mobile_session_id=claims.get("sid"),
                         ui_mode=NEW_USER_MODE)


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest, request: Request, response: Response):
    from core import client_region
    ip = client_region.client_ip(request) or (request.client.host if request.client else "unknown")
    await _check_rate_limit(f"login:{ip}", limit=5, window=60)

    account = body.username.strip()
    # Demo seats: several login names sign in as one enterprise account, each
    # with its own password (auth/demo_seats.py).
    from auth import demo_seats
    seat = demo_seats.resolve_login(account)
    user = await _user_repo.get_by_username(seat.username if seat else account)
    if not user and "@" in account:
        user = await _user_repo.get_by_email(account.lower())
    if not user:
        raise _coded_error(401, "AUTH_INVALID_CREDENTIALS", "Invalid credentials")

    if not user.get("is_active", True):
        raise HTTPException(status_code=403, detail="Account is disabled")

    # Check lockout. Seat logins skip the account-level lock (and never feed
    # it, below): one seat's typos must not shut the enterprise's other seats
    # out. The per-IP limit above still bounds guessing.
    if not seat and user.get("locked_until"):
        locked = datetime.fromisoformat(user["locked_until"])
        if locked > datetime.now(timezone.utc):
            raise HTTPException(status_code=423, detail="Account locked. Try again later.")
        else:
            await _user_repo.reset_failed_login(user["id"])

    if seat and not verify_password(body.password, seat.password_hash):
        raise _coded_error(401, "AUTH_INVALID_CREDENTIALS", "Invalid credentials")
    if not seat and not verify_password(body.password, user.get("password_hash", "")):
        count = await _user_repo.increment_failed_login(user["id"])
        if count >= 5:
            lock_until = datetime.now(timezone.utc) + timedelta(minutes=15)
            await _user_repo.lock_until(user["id"], lock_until.isoformat())
            from audit import record
            await record(
                user["id"],
                user.get("default_workspace_id"),
                "auth.lockout",
                "user",
                user["id"],
                {"locked_until": lock_until.isoformat()},
                request,
            )
            raise HTTPException(status_code=423, detail="Account locked for 15 minutes")
        raise _coded_error(401, "AUTH_INVALID_CREDENTIALS", "Invalid credentials")

    # Reset failed count on success
    if user.get("failed_login_count", 0) > 0:
        await _user_repo.reset_failed_login(user["id"])

    from auth.mobile import login_claims
    claims = await login_claims(request, user["id"])
    access = create_access_token(user["id"], user.get("role", "user"), session_claims=claims)
    refresh = create_refresh_token(user["id"], session_claims=claims)
    response.set_cookie(
        key="refresh_token", value=refresh, httponly=True, secure=False,
        samesite="lax", max_age=7 * 24 * 3600, path="/api/auth",
    )

    from light.mode import ui_mode

    safe = _safe_user(user)
    if seat:
        safe["demo"] = demo_seats.for_seat(seat)
        demo_seats.record_login(seat, ip, request.headers.get("user-agent", ""))
    return TokenResponse(access_token=access, user=safe, mobile_session_id=claims.get("sid"),
                         ui_mode=await ui_mode(user["id"]))


@router.get("/demo/login-log")
async def demo_login_log(current_user: dict = Depends(get_current_user)):
    """Demo build: when each of the enterprise's logins signed in (Settings → 登录日志)."""
    from auth import demo_seats
    user = await _user_repo.get(current_user["user_id"])
    return {"items": demo_seats.login_log((user or {}).get("username"))}


@router.get("/demo/operation-log")
async def demo_operation_log(current_user: dict = Depends(get_current_user)):
    """Demo build: what the enterprise did, read back from its own records (操作日志)."""
    from auth import demo_oplog, demo_seats
    user = await _user_repo.get(current_user["user_id"])
    if not demo_seats.for_username((user or {}).get("username")):
        return {"items": []}
    return {"items": await demo_oplog.operation_log(current_user["user_id"])}


@router.get("/logto/config")
async def logto_config(request: Request):
    """Public values the browser needs to start the PKCE flow.

    ``sso_available`` says whether Logto is configured at all; ``enabled`` says
    whether it is the way in for this caller. Outside mainland China the
    default is the e-mail form (``preferred: "password"``), and ``enabled`` is
    false so a client that predates these fields shows that form too.
    """
    from auth.logto import public_config
    from core import client_region
    from core.config import get_config

    config = get_config()
    data = public_config()
    region = client_region.region_of(request)
    data["sso_available"] = bool(data["enabled"])
    data["region"] = region
    data["region_gate"] = client_region.enabled()
    data["preferred"] = "sso" if data["enabled"] and region == client_region.CN else "password"
    if region != client_region.CN:
        data["enabled"] = False
    data["redirect_uri"] = config.logto_redirect_uri
    data["post_logout_redirect_uri"] = config.logto_post_logout_redirect_uri
    # Read by the sign-in page whether or not SSO is on: it hides the sign-up link.
    data["registration_enabled"] = bool(getattr(config, "registration_enabled", True))
    return data


@router.get("/logto/logout")
async def logto_logout(request: Request):
    """Clear OpenBox and enter Logto's end-session flow in one navigation.

    Keeping this as a top-level browser navigation is deliberate: clearing the
    SPA store first makes the auth guard render `/login`, whose SSO entry can
    start a fresh authorize request before Logto has finished signing out.
    """
    from auth.logto import public_config
    from core.config import get_config

    config = get_config()
    public = public_config()
    post_logout = config.logto_post_logout_redirect_uri or "/"
    if public["enabled"]:
        issuer = public["issuer"].rstrip("/")
        query = urlencode({
            'client_id': public['app_id'],
            'post_logout_redirect_uri': post_logout,
        })
        target = f"{issuer}/session/end?{query}"
    else:
        target = post_logout

    response = RedirectResponse(target, status_code=302)
    await _revoke_refresh_cookie(request, response)
    return response


@router.post("/logto/exchange", response_model=TokenResponse)
async def logto_exchange(body: LogtoExchangeRequest, request: Request, response: Response):
    """Trade a Logto authorization code for an OpenBox session.

    The browser ran the PKCE dance up to the redirect; we complete the code
    exchange server-side (avoids Logto's CORS allowlist), verify the resulting
    ID token against JWKS, then upsert the user and issue our own JWT.
    """
    from auth.logto import LogtoError, exchange_code, is_enabled, verify_id_token
    from core.config import get_config

    if not is_enabled():
        raise HTTPException(status_code=503, detail="Logto is not configured on this server")

    ip = request.client.host if request.client else "unknown"
    await _check_rate_limit(f"logto:{ip}", limit=20, window=60)

    redirect_uri = body.redirect_uri or get_config().logto_redirect_uri
    try:
        tokens = await exchange_code(body.code, body.code_verifier, redirect_uri)
        claims = verify_id_token(tokens["id_token"])
    except LogtoError as e:
        log.warning(f"Logto sign-in rejected from {ip}: {e}")
        raise HTTPException(status_code=401, detail=str(e))

    return await _sign_in_logto_identity(claims, request, response)


@router.post("/logto/id-token", response_model=TokenResponse)
async def logto_id_token(body: LogtoIdTokenRequest, request: Request, response: Response):
    """Trade a verified Logto ID token for an OpenBox session.

    The mobile app runs the PKCE flow itself through Logto's own SDK, which is
    registered as a public native client and therefore completes the code
    exchange on the device — there is no code left for this server to redeem.
    What it hands over is the resulting ID token, and JWKS verification is
    what makes that safe to trust: same signature, issuer, audience and expiry
    checks the exchange path applies, landing on the same account.
    """
    from auth.logto import LogtoError, is_enabled, verify_id_token

    if not is_enabled():
        raise HTTPException(status_code=503, detail="Logto is not configured on this server")

    ip = request.client.host if request.client else "unknown"
    await _check_rate_limit(f"logto:{ip}", limit=20, window=60)

    try:
        claims = verify_id_token(body.id_token)
    except LogtoError as e:
        log.warning(f"Logto sign-in rejected from {ip}: {e}")
        raise HTTPException(status_code=401, detail=str(e))

    return await _sign_in_logto_identity(claims, request, response, native=True)


async def _sign_in_logto_identity(
    claims: dict, request: Request, response: Response, *, native: bool = False
) -> TokenResponse:
    """Verified Logto claims in, an OpenBox session out.

    Shared by both sign-in shapes — the web's server-side code exchange and the
    mobile SDK's ID token — so a person arriving from either client provisions
    and resolves to exactly one account.
    """
    from auth.contact import verified_phone
    from auth.logto import PROVIDER, derive_username
    from light.mode import NEW_USER_MODE

    subject = str(claims["sub"])
    email = claims.get("email")
    avatar = claims.get("picture")
    phone_number = verified_phone(claims)

    # Keyed on `sub` only. A local username/password account with the same email
    # stays a separate user — silently merging identities across auth methods is
    # an account-takeover foot-gun, so we don't.
    user = await _user_repo.get_by_oauth(PROVIDER, subject)
    if user is None:
        username = derive_username(claims)
        if await _user_repo.get_by_username(username):
            username = f"{username}-{subject[:6]}"

        user_id = generate_id()
        created = await _user_repo.create(
            id=user_id, username=username, password_hash=None, email=email,
            oauth_provider=PROVIDER, oauth_id=subject, avatar_url=avatar, ui_mode=NEW_USER_MODE,
            phone_number=phone_number,
        )
        from billing.signup_gift import grant_signup_gift_safely
        await grant_signup_gift_safely(created.get("default_workspace_id"), user_id)
        from light.first_video import offer as offer_first_video
        await offer_first_video(user_id)

        user = await _user_repo.get(user_id)
        from audit import record
        await record(
            user_id,
            user.get("default_workspace_id"),
            "auth.register",
            "user",
            user_id,
            {"provider": PROVIDER},
            request,
        )
        log.info(f"Provisioned Logto user {username} ({user_id})")

    if not user.get("is_active", True):
        raise HTTPException(status_code=403, detail="Account is disabled")

    if "phone_number" in claims or "phone_number_verified" in claims:
        await _user_repo.sync_verified_phone(user["id"], phone_number)

    from auth.mobile import login_claims
    claims = await login_claims(request, user["id"], native=native)
    access = create_access_token(user["id"], user.get("role", "user"), session_claims=claims)
    refresh_token = create_refresh_token(user["id"], session_claims=claims)
    response.set_cookie(
        key="refresh_token", value=refresh_token, httponly=True, secure=False,
        samesite="lax", max_age=7 * 24 * 3600, path="/api/auth",
    )
    from light.mode import ui_mode

    return TokenResponse(access_token=access, user=_safe_user(user), mobile_session_id=claims.get("sid"),
                         ui_mode=await ui_mode(user["id"]))


@router.post("/refresh")
async def refresh(request: Request, response: Response):
    token = request.cookies.get("refresh_token")
    if not token:
        raise HTTPException(status_code=401, detail="No refresh token")

    # Check if refresh token is blacklisted
    if _cache and await _cache.exists(_blacklist_key(token)):
        raise HTTPException(status_code=401, detail="Token has been revoked")

    payload = decode_refresh_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    user_id = payload.get("sub")
    user = await _user_repo.get(user_id)
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    if not user.get("is_active", True):
        raise HTTPException(status_code=403, detail="Account is disabled")
    from auth.mobile import refresh_claims
    claims = await refresh_claims(payload, request)
    access = create_access_token(user_id, user.get("role", "user"), session_claims=claims)
    new_refresh = create_refresh_token(user_id, session_claims=claims)
    response.set_cookie(
        key="refresh_token", value=new_refresh, httponly=True, secure=False,
        samesite="lax", max_age=7 * 24 * 3600, path="/api/auth",
    )

    return {"access_token": access, "token_type": "bearer", "mobile_session_id": claims.get("sid")}


@router.post("/logout")
async def logout(request: Request, response: Response, current_user: dict = Depends(get_current_user)):
    if current_user.get("mobile_session_id"):
        from auth.mobile import revoke_session
        await revoke_session(current_user["user_id"], current_user["mobile_session_id"])
    await _revoke_refresh_cookie(request, response)
    return {"ok": True}


@router.post("/ticket")
async def get_ticket(body: TicketBody | None = None, current_user: dict = Depends(get_current_user),
                     _workspace=Depends(get_workspace)):
    ticket = await create_ticket(current_user["user_id"], current_user.get("role", "user"),
        workspace_id=current_user.get("workspace_id"), client=current_user.get("client", "web"),
        mobile_session_id=current_user.get("mobile_session_id"), audience=body.audience if body else None)
    return {"ticket": ticket}


@router.post("/extension-auth")
async def extension_auth(body: ExtensionAuthRequest):
    """Authenticate Chrome extension via refresh_token value (sent in body).

    Returns a one-time ticket for WebSocket connection + user info.
    """
    if _cache and await _cache.exists(_blacklist_key(body.refresh_token)):
        raise HTTPException(status_code=401, detail="Token has been revoked")

    payload = decode_refresh_token(body.refresh_token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired refresh token")

    user_id = payload.get("sub")
    user = await _user_repo.get(user_id)
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    from auth.mobile import validate_claims
    await validate_claims(payload)
    # Extension tickets also pin their workspace at issuance. Resolving the
    # default only when a relay connects could silently switch its desktop.
    from auth.socket_access import SocketAccess
    workspace_id = user.get("default_workspace_id")
    await SocketAccess(user_id, workspace_id, payload.get("client"), payload.get("sid"), True).check()
    ticket = await create_ticket(user_id, user.get("role", "user"), client=payload.get("client"),
                                 mobile_session_id=payload.get("sid"), workspace_id=workspace_id)
    return {"ticket": ticket, "user": _safe_user(user)}


@router.get("/me/prompt-history")
async def get_prompt_history(current_user: dict = Depends(get_current_user)):
    # For now return empty list (will be populated when prompt history tracking is added)
    return []


@router.get("/me")
async def get_me(current_user: dict = Depends(get_current_user)):
    user = await _user_repo.get(current_user["user_id"])
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return _safe_user(user)


@router.get("/me/preferences")
async def get_preferences(current_user: dict = Depends(get_current_user)):
    prefs = await _pref_repo.get(current_user["user_id"])
    return prefs or {}


@router.put("/me/preferences")
async def update_preferences(body: PreferencesUpdate, current_user: dict = Depends(get_current_user)):
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    # Portrait object references can only be written by the bounded avatar
    # upload endpoint, never supplied through arbitrary preference JSON.
    if isinstance(fields.get("extra"), dict):
        fields["extra"].pop("assistant_companion", None)
    from session.image_pref import KEY, options
    from core.config import get_config
    chosen = fields.pop(KEY, None)
    if chosen is None and KEY in (fields.get("extra") or {}):
        chosen = fields["extra"][KEY]
    if chosen is not None:
        if not any(item["id"] == chosen and item["available"] for item in options(get_config())):
            raise HTTPException(status_code=400, detail="Image provider is not configured or unavailable")
        fields["extra"] = {**(fields.get("extra") or {}), KEY: chosen}
    from core.ui_language import PREFERENCE_KEY as LANG_KEY, is_language
    lang = fields.pop("ui_language", None)
    if lang is None and LANG_KEY in (fields.get("extra") or {}):
        lang = fields["extra"][LANG_KEY]
    if lang is not None:
        if not is_language(lang):
            raise HTTPException(status_code=400, detail="ui_language must be zh-CN, en-US or vi-VN")
        fields["extra"] = {**(fields.get("extra") or {}), LANG_KEY: lang}
    from core.device_locale import TIMEZONE_KEY, valid_timezone
    zone = (fields.get("extra") or {}).get(TIMEZONE_KEY)
    if zone is not None and valid_timezone(zone) is None:
        raise HTTPException(status_code=400, detail="Unknown IANA time zone")
    result = await _pref_repo.upsert(current_user["user_id"], **fields)
    return result


def _safe_user(user: dict) -> dict:
    """Remove sensitive fields from user dict."""
    safe = {k: v for k, v in user.items() if k not in ("password_hash",)}
    from auth import demo_seats
    demo = demo_seats.for_username(user.get("username"))
    if demo:
        safe["demo"] = demo
    return safe
