"""Sandbox asset delivery installs its helper without a shared /tmp race."""
import re
from types import SimpleNamespace

import pytest

from sandbox import assets


@pytest.mark.asyncio
async def test_private_motion_material_never_reaches_desktop_oss_signing(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from db.models.file_asset import MOTION_VOICE_REFERENCE_ID_PREFIX
    from sandbox import managed_cache

    private = SimpleNamespace(id=MOTION_VOICE_REFERENCE_ID_PREFIX + "test")
    oss = SimpleNamespace(presign_get=Mock())
    assert await assets.deliver(None, "test-fixture", oss, [private]) == []
    oss.presign_get.assert_not_called()

    command = AsyncMock()
    monkeypatch.setattr(managed_cache, "command", command)
    with pytest.raises(RuntimeError, match="Private template material"):
        await managed_cache.materialize(None, private, "https://fixture.invalid")
    command.assert_not_awaited()


@pytest.mark.asyncio
async def test_cache_recovery_refuses_to_issue_a_private_asset_upload_grant(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from db.models.file_asset import MOTION_VOICE_REFERENCE_ID_PREFIX
    from sandbox import cache_recovery

    status = {"protocol": "managed_cache_v1", "space": {"available_fraction": 1}, "counts": {},
              "pending": [{"id": MOTION_VOICE_REFERENCE_ID_PREFIX + "old", "state": "uploading"}]}
    response = SimpleNamespace(status_code=200, raise_for_status=Mock(), json=lambda: status)
    client = SimpleNamespace(get=AsyncMock(return_value=response), post=AsyncMock())

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return client

        async def __aexit__(self, *_args):
            pass

    db = Mock(side_effect=AssertionError("The private ID must be refused before loading the asset"))
    monkeypatch.setattr("db.base.get_db_session", db)
    monkeypatch.setattr("core.oss.get_oss", lambda: object())
    monkeypatch.setattr("db.repository.cloud_desktop_repo._snapshot_conditions", lambda _: [])
    monkeypatch.setattr("sandbox.channel.route_for_record", lambda _: ("test.invalid", 1, "offline"))
    monkeypatch.setattr(cache_recovery.httpx, "AsyncClient", Client)
    await cache_recovery.recover_desktop({"pool_state": "assigned", "tunnel_state": "up"})
    db.assert_not_called()
    client.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_cli_uses_a_unique_temporary_file():
    commands: list[str] = []

    class Client:
        async def execute(self, command: str, *, timeout: int):
            commands.append(command)
            assert timeout == 30
            return SimpleNamespace(exit_code=0, stderr="")

    assets._installed.clear()
    await assets.ensure_cli(Client(), "desktop-test")
    await assets.ensure_cli(Client(), "desktop-test")

    assert len(commands) == 1
    assert "mktemp" in commands[0]
    assert '"$obx_file_tmp"' in commands[0]
    assert "> /tmp/.obx-file" not in commands[0]


def test_attach_accepts_every_relation_field_it_writes():
    """A name used in the body but missing from the signature is a NameError.

    It only fires when a caller actually reaches that line, so the whole suite
    stayed green while `share_file` was broken in production: adding
    `relation_ordinal` to the FileRelation without adding the parameter got
    past every test here because nothing called this function.
    """
    import inspect

    from sandbox.assets import attach_sandbox_image

    source = inspect.getsource(attach_sandbox_image)
    parameters = set(inspect.signature(attach_sandbox_image).parameters)

    used = set(re.findall(r"\b(relation_[a-z_]+|pin_part)\b", source))
    missing = used - parameters
    assert not missing, f"used in the body but not a parameter: {sorted(missing)}"


def test_relation_ordinal_reaches_the_file_relation():
    """Concurrent shots attach in completion order; the ordinal is what fixes it."""
    import inspect

    from sandbox.assets import attach_sandbox_image

    source = inspect.getsource(attach_sandbox_image)
    assert "ordinal=relation_ordinal" in source


@pytest.mark.asyncio
@pytest.mark.parametrize(("mime", "etag", "fingerprint"), [
    ("video/mp4", None, None),
    ("image/png", '"0123456789abcdef0123456789ABCDEF"', "oss:1234:0123456789abcdef0123456789abcdef"),
    ("image/png", "0123456789abcdef0123456789abcdef-2", None),
])
async def test_attach_runs_end_to_end_and_carries_the_relation(monkeypatch, mime, etag, fingerprint):
    """Execute the body, not just its signature.

    Three tools share this function — share_file, view_image and the computer
    tool's screenshot — and until now nothing ever called it in a test. That
    is how a name used in the body but missing from the parameters shipped:
    `NameError` only fires on the line that runs, so 1215 green tests said
    nothing while file delivery was broken in production.
    """
    from sandbox import assets as module

    saved = {}

    class _Oss:
        bucket = "b"
        region = "cn-hangzhou"
        endpoint = "https://oss.test"
        host = "oss.test"
        internal_host = "oss-internal.test"

        def presign_put(self, key, mime, **kw):
            saved["key"] = key
            return "https://oss.test/put"

        async def head(self, key):
            return {"size": 1234, "etag": etag}

    class _Sandbox:
        base_url = "http://desktop"

        async def execute(self, command, timeout=None):
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def add(self, row):
            saved["asset"] = row

        async def commit(self):
            return None

        async def execute(self, *a, **kw):
            return SimpleNamespace(first=lambda: None, scalars=lambda: SimpleNamespace(all=list))

    async def _save_part(part, **kw):
        saved["part"] = part

    monkeypatch.setattr(module, "ensure_cli", lambda *a, **kw: _noop())
    monkeypatch.setattr("core.oss.get_oss", lambda: _Oss())
    monkeypatch.setattr("db.base.get_db_session", lambda: _Session())
    monkeypatch.setattr("session.session.save_part", _save_part)
    monkeypatch.setattr(module, "_session_project", lambda *a, **kw: _none())

    ctx = SimpleNamespace(run_fence=None, user_id="u1", session_id="s1", message_id="m1",
                          part_id="p1", sandbox=_Sandbox())

    asset_id, size = await module.attach_sandbox_image(
        ctx, "/workspace/shot1", mime, 1234, name="shot1",
        relation_kind="video_segment", relation_role="intermediate",
        relation_ordinal=7, relation_label="第 7 段",
    )

    assert asset_id.startswith("asset")
    assert size == 1234
    # The ordinal is the whole point: concurrent shots attach in completion
    # order, so without it the chat labels the last shot "第 2 段".
    assert saved["part"].relation.ordinal == 7
    assert saved["part"].relation.kind == "video_segment"
    assert (saved["part"].relation.metadata or {}).get("content_fingerprint") == fingerprint


async def _noop():
    return None


async def _none():
    return None
