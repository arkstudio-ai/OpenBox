"""Tests for sandbox manager health check and stale container cleanup."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import httpx

from sandbox.manager import SandboxManager, SandboxInfo, _map_key
from sandbox.client import SandboxClient, USER_SCOPE_HEADER, user_scope_for
from sandbox.provider import SandboxProvider


@pytest.fixture
def manager(monkeypatch):
    async def legacy_owner(_session_id: str, user_id: str) -> str:
        return user_id

    monkeypatch.setattr("sandbox.ownership.owner_for_session", legacy_owner)
    # acquire() reads the provider's capabilities. Without a stub the lazy
    # proxy builds the configured provider, which for Docker needs a daemon.
    # Tests that exercise provider calls patch in their own.
    monkeypatch.setattr("sandbox.provider", MagicMock(
        spec=SandboxProvider, owns_containers=True, routes_per_user=False))
    return SandboxManager()


@pytest.fixture
def sandbox_info():
    return SandboxInfo(
        container_id="abc123",
        host="localhost",
        port=9000,
        api_key="test-key",
        project_id="proj1",
        session_ids={"sess1"},
        user_id="user1",
    )


# ── _verify_sandbox_alive ──

@pytest.mark.asyncio
async def test_verify_alive_returns_true_when_healthy(manager, sandbox_info):
    """Container responding 200 on /alive should be considered alive."""
    key = _map_key("user1", "proj1")
    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        result = await manager._verify_sandbox_alive(sandbox_info, key)
        assert result is True


@pytest.mark.asyncio
async def test_verify_alive_returns_false_when_connection_fails(manager, sandbox_info):
    """Connection error should make verify return False."""
    key = _map_key("user1", "proj1")
    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=httpx.ConnectError("refused"))
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        result = await manager._verify_sandbox_alive(sandbox_info, key)
        assert result is False


@pytest.mark.asyncio
async def test_verify_alive_returns_false_on_non_200(manager, sandbox_info):
    """Non-200 status should make verify return False."""
    key = _map_key("user1", "proj1")
    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        result = await manager._verify_sandbox_alive(sandbox_info, key)
        assert result is False


# ── _cleanup_stale_sandbox ──

@pytest.mark.asyncio
async def test_cleanup_stale_sandbox_clears_all_state(manager, sandbox_info):
    """Cleanup should remove sandbox from all manager and provider tracking."""
    key = _map_key("user1", "proj1")
    manager._project_map[key] = sandbox_info
    client = MagicMock(spec=SandboxClient)
    manager._clients[key] = {user_scope_for("user1"): client}
    manager._session_project["sess1"] = key
    manager._session_project["sess2"] = key

    mock_provider = MagicMock()
    mock_provider._containers = {"abc123": MagicMock()}
    mock_provider._api_keys = {"abc123": "key"}
    mock_provider._container_owners = {"abc123": "user1"}
    mock_provider._container_projects = {"abc123": "proj1"}

    with patch("sandbox.provider", mock_provider):
        await manager._cleanup_stale_sandbox(sandbox_info, key, "sess1")

    assert key not in manager._project_map
    assert key not in manager._clients
    assert "sess1" not in manager._session_project
    assert "sess2" not in manager._session_project
    assert "abc123" not in mock_provider._containers
    assert "abc123" not in mock_provider._api_keys
    assert "abc123" not in mock_provider._container_owners
    assert "abc123" not in mock_provider._container_projects
    client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_unresponsive_external_sandbox_preserves_warm_client_projection(
    manager,
    sandbox_info,
):
    """A Wuying tunnel outage must not replace the cache-owning client."""

    key = _map_key("user1", "default")
    sandbox_info.project_id = "default"
    warm_client = MagicMock(spec=SandboxClient)
    warm_client.catalogue_generation = "warm-generation"
    manager._project_map[key] = sandbox_info
    manager._clients[key] = {user_scope_for("user1"): warm_client}
    manager._session_project["sess1"] = key
    manager._verify_sandbox_alive = AsyncMock(return_value=False)
    manager.ensure_session_dir = AsyncMock()

    external_provider = MagicMock()
    external_provider.owns_containers = False
    external_provider.get_user_container = MagicMock(
        side_effect=AssertionError("must not rebuild an external sandbox client")
    )

    with patch("sandbox.provider", external_provider):
        client = await manager.get_client("sess1", user_id="user1")

    assert client is warm_client
    assert manager._clients[key] == {user_scope_for("user1"): warm_client}
    assert manager._project_map[key] is sandbox_info
    assert manager._session_project["sess1"] == key
    manager.ensure_session_dir.assert_not_awaited()


async def test_catalogue_acquire_skips_preparation_but_still_checks_route(manager, sandbox_info):
    key = _map_key("user1")
    manager._project_map[key] = sandbox_info
    client = MagicMock(spec=SandboxClient)
    manager._clients[key] = {user_scope_for("user1"): client}
    manager._verify_sandbox_alive = AsyncMock(return_value=True)
    manager.ensure_session_dir = AsyncMock()
    provider = MagicMock(owns_containers=False, routes_per_user=True)
    provider.resolve_user_container = AsyncMock(return_value=MagicMock(
        id=sandbox_info.container_id, host=sandbox_info.host, port=sandbox_info.port,
        api_key=sandbox_info.api_key))
    with patch("sandbox.provider", provider):
        assert await manager.get_client("sess1", user_id="user1", prepare=False) is client
        manager._verify_sandbox_alive.assert_not_awaited()
        manager.ensure_session_dir.assert_not_awaited()
        provider.resolve_user_container.side_effect = PermissionError("revoked")
        with pytest.raises(PermissionError):
            await manager.get_client("sess1", user_id="user1", prepare=False)
    assert provider.resolve_user_container.await_count == 2


# ── acquire() with dead container ──

@pytest.mark.asyncio
async def test_acquire_detects_dead_container_in_project_map(manager, sandbox_info):
    """acquire() should detect a dead container and create a new one."""
    key = _map_key("user1", "default")
    # Pre-populate with a dead sandbox
    sandbox_info.project_id = "default"
    manager._project_map[key] = sandbox_info
    manager._clients[key] = {user_scope_for("user1"): MagicMock(spec=SandboxClient)}
    manager._session_project["sess1"] = key

    # Mock _verify_sandbox_alive to return False (dead container)
    async def mock_verify(sb, k):
        return False

    manager._verify_sandbox_alive = mock_verify

    mock_info = MagicMock()
    mock_info.id = "new123"
    mock_info.host = "localhost"
    mock_info.port = 9001
    mock_info.api_key = "new-key"

    mock_provider = MagicMock()
    mock_provider._containers = {"abc123": MagicMock()}
    mock_provider._api_keys = {"abc123": "key"}
    mock_provider._container_owners = {"abc123": "user1"}
    mock_provider._container_projects = {"abc123": "default"}
    mock_provider.get_user_container = MagicMock(return_value=None)
    mock_provider.create_container = AsyncMock(return_value=mock_info)

    manager.ensure_session_dir = AsyncMock()

    with patch("sandbox.provider", mock_provider):
        result = await manager.acquire("sess1", "default", user_id="user1")

    assert result.container_id == "new123"
    assert result.port == 9001


@pytest.mark.asyncio
async def test_acquire_reuses_alive_container(manager, sandbox_info):
    """acquire() should reuse container when it's alive."""
    key = _map_key("user1", "default")
    sandbox_info.project_id = "default"
    manager._project_map[key] = sandbox_info
    manager._clients[key] = {user_scope_for("user1"): MagicMock(spec=SandboxClient)}

    manager._verify_sandbox_alive = AsyncMock(return_value=True)
    manager.ensure_session_dir = AsyncMock()

    result = await manager.acquire("sess2", "default", user_id="user1")

    assert result.container_id == "abc123"
    assert "sess2" in result.session_ids


@pytest.mark.asyncio
async def test_acquire_rebuilds_client_with_the_retained_physical_desktop_id(manager, sandbox_info):
    sandbox_info.container_id = "ecd-retained-fixture"
    manager._project_map[_map_key("user1", "default")] = sandbox_info
    manager._verify_sandbox_alive = AsyncMock(return_value=True)
    manager.ensure_session_dir = AsyncMock()
    result = await manager.acquire("sess2", "default", user_id="user1")
    assert result is sandbox_info
    assert manager._clients[_map_key("user1", "default")][user_scope_for("user1")].desktop_id == "ecd-retained-fixture"


@pytest.mark.asyncio
async def test_acquire_does_not_reuse_other_users_container(manager, sandbox_info):
    """acquire() must NOT reuse a container belonging to a different user."""
    key_user1 = _map_key("user1", "default")
    sandbox_info.project_id = "default"
    manager._project_map[key_user1] = sandbox_info
    manager._clients[key_user1] = {user_scope_for("user1"): MagicMock(spec=SandboxClient)}

    manager._verify_sandbox_alive = AsyncMock(return_value=True)
    manager.ensure_session_dir = AsyncMock()

    mock_info = MagicMock()
    mock_info.id = "user2container"
    mock_info.host = "localhost"
    mock_info.port = 9002
    mock_info.api_key = "user2-key"

    mock_provider = MagicMock()
    mock_provider.get_user_container = MagicMock(return_value=None)
    mock_provider.create_container = AsyncMock(return_value=mock_info)

    with patch("sandbox.provider", mock_provider):
        result = await manager.acquire("sess-user2", "default", user_id="user2")

    # user2 should get their own container, NOT user1's
    assert result.container_id == "user2container"
    assert result.user_id == "user2"
    user2_client = manager._clients[_map_key("user2", "default")][user_scope_for("user2")]
    assert user2_client._headers[USER_SCOPE_HEADER] == user_scope_for("user2")


# ── get_client() with dead container ──

@pytest.mark.asyncio
async def test_get_client_re_acquires_when_dead(manager, sandbox_info):
    """get_client() should re-acquire when existing sandbox is dead."""
    key = _map_key("user1", "default")
    sandbox_info.project_id = "default"
    manager._project_map[key] = sandbox_info
    old_client = MagicMock(spec=SandboxClient)
    manager._clients[key] = {user_scope_for("user1"): old_client}
    manager._session_project["sess1"] = key

    verify_call_count = 0

    async def mock_verify(sb, k):
        nonlocal verify_call_count
        verify_call_count += 1
        if verify_call_count == 1:
            return False  # Dead on first check
        return True  # Alive after re-acquire

    manager._verify_sandbox_alive = mock_verify

    mock_provider_obj = MagicMock()
    mock_provider_obj._containers = {"abc123": MagicMock()}
    mock_provider_obj._api_keys = {"abc123": "key"}
    mock_provider_obj._container_owners = {"abc123": "user1"}
    mock_provider_obj._container_projects = {"abc123": "default"}
    mock_provider_obj.get_user_container = MagicMock(return_value=None)

    new_info = MagicMock()
    new_info.id = "new456"
    new_info.host = "localhost"
    new_info.port = 9002
    new_info.api_key = "new-key2"
    mock_provider_obj.create_container = AsyncMock(return_value=new_info)

    manager.ensure_session_dir = AsyncMock()

    with patch("sandbox.provider", mock_provider_obj):
        client = await manager.get_client("sess1", user_id="user1")

    # Should have gotten a new client (not the old dead one)
    assert client is not old_client
    assert key in manager._clients


# ── members of one workspace ──

def _one_workspace(monkeypatch):
    async def workspace_of(_session_id: str, _user_id: str) -> str:
        return "w1"

    monkeypatch.setattr("sandbox.ownership.owner_for_session", workspace_of)


async def test_members_of_one_workspace_send_their_own_scope_to_the_shared_sandbox(manager, monkeypatch):
    _one_workspace(monkeypatch)
    manager._verify_sandbox_alive = AsyncMock(return_value=True)
    manager._ensure_session_dir = AsyncMock()
    provider = MagicMock(spec=SandboxProvider, owns_containers=True, routes_per_user=False)
    provider.get_user_container = MagicMock(return_value=None)
    provider.create_container = AsyncMock(return_value=MagicMock(id="w1-box", host="localhost", port=9000,
                                                                 api_key="key"))
    with patch("sandbox.provider", provider):
        alice = await manager.get_client("s-alice", user_id="alice")
        bob = await manager.get_client("s-bob", user_id="bob")
        assert await manager.get_client("s-alice", user_id="alice") is alice

    provider.create_container.assert_awaited_once()
    assert alice._headers[USER_SCOPE_HEADER] == user_scope_for("alice")
    assert bob._headers[USER_SCOPE_HEADER] == user_scope_for("bob")
    assert manager.cached_client("w1", user_id="bob") is bob
    await manager.release_all(destroy=False)


async def test_a_member_joining_an_unresponsive_external_desktop_keeps_the_warm_client(
    manager, sandbox_info, monkeypatch,
):
    _one_workspace(monkeypatch)
    sandbox_info.user_id = "w1"
    warm = MagicMock(spec=SandboxClient)
    manager._project_map["w1"] = sandbox_info
    manager._clients["w1"] = {user_scope_for("alice"): warm}
    manager._session_project["sess1"] = "w1"
    manager._verify_sandbox_alive = AsyncMock(return_value=False)
    manager._ensure_session_dir = AsyncMock()
    external = MagicMock(owns_containers=False, routes_per_user=False)
    external.get_user_container = MagicMock(side_effect=AssertionError("must not rebuild"))

    with patch("sandbox.provider", external):
        bob = await manager.get_client("s-bob", user_id="bob")
        assert await manager.get_client("sess1", user_id="alice") is warm

    assert bob is not warm
    assert bob._headers[USER_SCOPE_HEADER] == user_scope_for("bob")
    await bob.aclose()


@pytest.mark.parametrize("running", [False, True], ids=["new container", "running container"])
async def test_a_docker_run_makes_its_session_directory_once(manager, sandbox_info, monkeypatch, running):
    """Opening a run's space checks the container; the step's preparation alone makes the directory."""
    from types import SimpleNamespace
    from sandbox import plugin
    monkeypatch.setattr("sandbox.sandbox_manager", manager)
    monkeypatch.setattr("sandbox.entitlement.subscription_sandbox_enabled", lambda: False)
    manager._verify_sandbox_alive = AsyncMock(return_value=True)
    manager.ensure_session_dir = AsyncMock()
    provider = MagicMock(spec=SandboxProvider, owns_containers=True, routes_per_user=False)
    provider.get_user_container = MagicMock(return_value=None)
    provider.create_container = AsyncMock(return_value=MagicMock(id="box", host="localhost", port=9000,
                                                                 api_key="key"))
    if running:
        manager._project_map[_map_key("user1")] = sandbox_info
    space = plugin.SandboxExecutionSpace()
    with patch("sandbox.provider", provider):
        client = await space.open("sess1", "user1", run=SimpleNamespace(workspace_id=None))
        await space.prepare(client, "sess1")

    manager.ensure_session_dir.assert_awaited_once_with(client, "sess1")
    assert manager._verify_sandbox_alive.await_count == (1 if running else 0)
    assert provider.create_container.await_count == (0 if running else 1)
    await manager.release_all(destroy=False)


# ── management calls ──

@pytest.mark.parametrize("owns_containers", [False, True], ids=["external desktop", "owned container"])
async def test_a_warm_management_call_costs_no_directory_setup(manager, monkeypatch, owns_containers):
    """Each skills or MCP page call paid an /alive probe, a mkdir and three SQL reads for a synthetic session."""
    from collections import Counter
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from models.container import ContainerInfo, ContainerStatus

    calls = Counter()

    class Client:
        def __init__(self, **kwargs):
            self.workspace_id = kwargs.get("workspace_id")

        async def alive(self):
            calls["alive"] += 1
            return True

        async def execute(self, command, timeout=120, workdir="/workspace"):
            calls["execute"] += 1
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

        async def aclose(self):
            pass

    @asynccontextmanager
    async def db_session():
        calls["sql session"] += 1
        yield SimpleNamespace(scalar=AsyncMock(return_value=None))

    async def project_id_for(_session_id):
        calls["project_id_for"] += 1
        return None

    monkeypatch.setattr("sandbox.manager.SandboxClient", Client)
    monkeypatch.setattr("sandbox.privacy.get_db_session", db_session)
    monkeypatch.setattr("session.session.project_id_for", project_id_for)
    provider = MagicMock(spec=SandboxProvider, owns_containers=owns_containers, routes_per_user=False)
    provider.get_user_container = MagicMock(return_value=ContainerInfo(
        id="box", name="box", status=ContainerStatus.RUNNING, image="img",
        created_at=datetime.now(timezone.utc), host="127.0.0.1", port=8000, api_key="k"))
    provider.client_base_url = None
    with patch("sandbox.provider", provider):
        first = await manager.get_client_any(user_id="u1", workspace_id="w1")
        calls.clear()
        for _ in range(3):
            assert await manager.get_client_any(user_id="u1", workspace_id="w1") is first

    # An owned container is still checked so that a dead one is replaced.
    assert calls == Counter({"alive": 3} if owns_containers else {})
