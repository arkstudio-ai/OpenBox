"""Permission decisions may become stricter, never looser, across layers."""

import asyncio
from types import SimpleNamespace

import pytest

import permission.permission as permission_mod
from agent.hooks import ToolHooks
from agent.loop import _get_permission_rules, _get_platform_guard_rules
from permission.permission import PermissionDeniedError, Rule
from tool.batch import BatchArgs, Invocation, execute as execute_batch
from tool.tool import ToolContext, ToolResult
from tests.unit.test_batch_parallel_safety import _batch_ctx, state  # noqa: F401


#: The grants of user-a stored with neither a project nor an execution-space kind.
ACCOUNT_WIDE = ("user-a", None, None)


@pytest.fixture(autouse=True)
def _isolated_permission_state(monkeypatch):
    permission_mod._approved.clear()
    permission_mod._loaded_users.clear()
    permission_mod._pending.clear()
    monkeypatch.setattr(permission_mod, "_get_redis_client", lambda: None)
    yield
    permission_mod._approved.clear()
    permission_mod._loaded_users.clear()
    permission_mod._pending.clear()


@pytest.mark.asyncio
async def test_persisted_allow_cannot_override_current_trusted_deny():
    permission_mod._approved[ACCOUNT_WIDE] = [
        Rule(permission="bash", pattern="*", action="allow"),
    ]

    with pytest.raises(PermissionDeniedError):
        await permission_mod.ask(
            session_id="session-a",
            permission="bash",
            patterns=["rm protected.txt"],
            config_rules=[Rule(permission="bash", pattern="*", action="deny")],
            user_id="user-a",
        )


@pytest.mark.asyncio
async def test_persisted_allow_can_resolve_a_current_trusted_ask(monkeypatch):
    permission_mod._approved[ACCOUNT_WIDE] = [
        Rule(permission="bash", pattern="*", action="allow"),
    ]
    published = []
    monkeypatch.setattr(permission_mod.bus, "publish", lambda *args: published.append(args))

    await permission_mod.ask(
        session_id="session-a",
        permission="bash",
        patterns=["echo safe"],
        config_rules=[Rule(permission="bash", pattern="*", action="ask")],
        user_id="user-a",
    )

    assert published == []
    assert permission_mod._pending == {}


@pytest.mark.asyncio
async def test_all_targets_are_preflighted_before_an_ask_is_published(monkeypatch):
    published = []
    monkeypatch.setattr(permission_mod.bus, "publish", lambda *args: published.append(args))

    with pytest.raises(PermissionDeniedError) as error:
        await permission_mod.ask(
            session_id="session-a",
            permission="read",
            patterns=["needs-confirmation.txt", "blocked.txt"],
            config_rules=[
                Rule(permission="read", pattern="needs-confirmation.txt", action="ask"),
                Rule(permission="read", pattern="blocked.txt", action="deny"),
            ],
            user_id="user-a",
        )

    assert error.value.pattern == "blocked.txt"
    assert published == []
    assert permission_mod._pending == {}


@pytest.mark.asyncio
async def test_platform_guard_cannot_be_relaxed_by_agent_or_user_allow():
    permission_mod._approved[ACCOUNT_WIDE] = [
        Rule(permission="read", pattern="*", action="allow"),
    ]
    hooks = ToolHooks(
        session_id="session-a",
        user_id="user-a",
        config_rules=[Rule(permission="*", pattern="*", action="allow")],
        agent_rules=[{"permission": "read", "pattern": "*", "action": "allow"}],
        guard_rules=[Rule(permission="read", pattern="secret/**", action="deny")],
    )

    blocked = await hooks.authorize_tool("read", {"file_path": "secret/token.txt"})

    assert blocked is not None
    assert blocked.metadata["blocked"] is True
    assert "platform policy" in blocked.output


@pytest.mark.asyncio
async def test_platform_guard_retains_a_later_narrow_exception():
    hooks = ToolHooks(
        session_id="session-a",
        user_id="user-a",
        config_rules=[Rule(permission="*", pattern="*", action="allow")],
        guard_rules=[
            Rule(permission="read", pattern="private/**", action="deny"),
            Rule(permission="read", pattern="private/public/**", action="allow"),
        ],
    )

    denied = await hooks.authorize_tool("read", {"file_path": "private/key.txt"})
    allowed = await hooks.authorize_tool(
        "read", {"file_path": "private/public/readme.txt"}
    )

    assert denied is not None and denied.metadata["blocked"] is True
    assert allowed is None


@pytest.mark.asyncio
async def test_agent_allow_cannot_skip_a_platform_guard_ask(monkeypatch):
    monkeypatch.setattr(permission_mod.bus, "publish", lambda *_a, **_k: None)
    hooks = ToolHooks(
        session_id="session-a",
        user_id="user-a",
        config_rules=[Rule(permission="*", pattern="*", action="allow")],
        agent_rules=[{"permission": "read", "pattern": "*", "action": "allow"}],
        guard_rules=[
            Rule(permission="read", pattern="review/**", action="ask")
        ],
    )

    authorization = asyncio.create_task(
        hooks.authorize_tool("read", {"file_path": "review/report.txt"})
    )
    for _ in range(100):
        pending = permission_mod.list_pending("user-a")
        if pending:
            break
        await asyncio.sleep(0)
    else:
        pytest.fail("deployment guard ask was skipped by the Agent allow")

    assert pending[0].tool == "read"
    await permission_mod.reply(pending[0].id, "once", user_id="user-a")
    assert await authorization is None

    # A previously persisted user Always grant is still allowed to resolve the
    # guard's ask; it does not alter a guard deny.
    permission_mod._approved[ACCOUNT_WIDE] = [
        Rule(permission="read", pattern="*", action="allow")
    ]
    assert await hooks.authorize_tool(
        "read", {"file_path": "review/second.txt"}
    ) is None


def test_configured_permission_rules_are_available_as_non_bypassable_guards():
    config = SimpleNamespace(
        permission={
            "read": {
                "private/**": "deny",
                "private/public/**": "allow",
            }
        }
    )

    guards = _get_platform_guard_rules(config)

    assert [(rule.pattern, rule.action) for rule in guards] == [
        ("private/**", "deny"),
        ("private/public/**", "allow"),
    ]


@pytest.mark.parametrize(
    "command",
    [
        "cat backend/.env",
        "python -c 'print(open(\"backend/.env.local\").read())'",
        "cat ~/.ssh/id_rsa",
        "cat ~/.config/service/credentials.json",
    ],
)
def test_bash_secret_reads_require_confirmation(command):
    config = SimpleNamespace(permission={})

    decision = permission_mod.evaluate("bash", command, _get_permission_rules(config))

    assert decision.action == "ask"


def test_ordinary_bash_command_preserves_main_automation():
    config = SimpleNamespace(permission={})

    decision = permission_mod.evaluate(
        "bash", "pytest -q tests/unit", _get_permission_rules(config)
    )

    assert decision.action == "allow"


@pytest.mark.asyncio
async def test_configured_bash_ask_executes_only_after_user_once_approval(monkeypatch):
    monkeypatch.setattr(permission_mod.bus, "publish", lambda *_a, **_k: None)
    hooks = ToolHooks(
        session_id="session-a",
        user_id="user-a",
        config_rules=_get_permission_rules(SimpleNamespace(permission={})),
        agent_rules=[{"permission": "bash", "pattern": "*", "action": "allow"}],
        guard_rules=_get_platform_guard_rules(SimpleNamespace(permission={"bash": "ask"})),
    )
    executed = []

    async def execute_fn(args, _ctx):
        executed.append(args["command"])
        return ToolResult(title="bash", output="ok")

    execution = asyncio.create_task(
        hooks.wrap_execute(
            "bash",
            execute_fn,
            {"command": "echo ordinary"},
            ToolContext(),
        )
    )
    for _ in range(100):
        pending = permission_mod.list_pending("user-a")
        if pending:
            break
        await asyncio.sleep(0)
    else:
        pytest.fail("ordinary Bash did not request permission")

    assert executed == []
    await permission_mod.reply(pending[0].id, "once", user_id="user-a")
    result = await execution

    assert executed == ["echo ordinary"]
    assert result.output == "ok"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (".env", "ask"),
        ("/workspace/project/.env.local", "ask"),
        ("/workspace/project/.env.example", "allow"),
        (".ssh/id_ed25519", "ask"),
        ("/workspace/project/.ssh", "ask"),
        ("/home/runner/.ssh/id_ed25519", "ask"),
        ("config/service-credentials.json", "ask"),
        ("src/settings.py", "allow"),
    ],
)
def test_direct_reads_keep_secret_guards_at_any_directory_depth(path, expected):
    config = SimpleNamespace(permission={})

    decision = permission_mod.evaluate("read", path, _get_permission_rules(config))

    assert decision.action == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_id", "args"),
    [
        ("grep", {"pattern": ".", "path": "/workspace/project/.env"}),
        ("grep", {"pattern": ".", "path": "/home/runner/.ssh/id_ed25519"}),
        ("grep", {"pattern": ".", "path": "config/service-credentials.json"}),
        ("glob", {"pattern": "**/.env", "path": "/workspace/project"}),
    ],
)
async def test_read_like_search_tools_cannot_bypass_a_sensitive_path_deny(
    tool_id, args
):
    hooks = ToolHooks(
        session_id="session-a",
        user_id="user-a",
        config_rules=[
            *_get_permission_rules(SimpleNamespace(permission={})),
            Rule(permission="read", pattern="**.env**", action="deny"),
            Rule(permission="read", pattern="**/.ssh/**", action="deny"),
            Rule(permission="read", pattern="**credentials**", action="deny"),
        ],
    )

    blocked = await hooks.authorize_tool(tool_id, args)

    assert blocked is not None
    assert blocked.metadata["blocked"] is True


@pytest.mark.asyncio
async def test_batch_grep_reuses_the_same_sensitive_read_authorization(state, monkeypatch):
    import tool.registry as registry
    from tool.grep import grep_tool

    hooks = ToolHooks(
        session_id="session-a",
        user_id="user-a",
        config_rules=[
            *_get_permission_rules(SimpleNamespace(permission={})),
            Rule(permission="read", pattern="**.env**", action="deny"),
        ],
    )
    monkeypatch.setitem(registry._tools, "grep", grep_tool)
    ctx = await _batch_ctx(hooks, available_tools=frozenset({"batch", "grep"}))

    result = await execute_batch(
        BatchArgs(
            invocations=[
                Invocation(
                    tool="grep",
                    parameters={"pattern": ".", "path": "/workspace/.env"},
                )
            ]
        ),
        ctx,
    )

    assert "Permission denied" in result.output
    assert "No matches" not in result.output


@pytest.fixture
def durable_grants(monkeypatch):
    """Always replies persist in memory; each row keeps the project and execution-space kind it was granted in."""
    rows = []

    async def loaded(user_id):
        permission_mod._loaded_users.add(user_id)

    async def persist(user_id, rule, *, project_id=None, execution_space_kind=None, raise_on_error=False):
        rows.append((user_id, project_id, execution_space_kind, rule.permission, rule.pattern))
        return True

    monkeypatch.setattr(permission_mod, "load_persisted_rules", loaded)
    monkeypatch.setattr(permission_mod, "_persist_rule", persist)
    monkeypatch.setattr(permission_mod.bus, "publish", lambda *_a, **_k: None)
    return rows


async def _answer_always(hooks, tool_id, args, ctx):
    """Run one call that asks, click Always on its card, and return the call's result."""
    call = asyncio.create_task(hooks.authorize_tool(tool_id, args, ctx=ctx))
    for _ in range(100):
        pending = permission_mod.list_pending("user-a")
        if pending:
            break
        await asyncio.sleep(0)
    else:
        pytest.fail(f"{tool_id} did not ask")
    await permission_mod.reply(pending[0].id, "always", user_id="user-a")
    return await call


@pytest.mark.asyncio
async def test_an_always_allow_in_one_project_does_not_answer_another(durable_grants):
    rules = [Rule(permission="bash", pattern="*", action="ask")]
    in_a = ToolHooks(session_id="session-a", user_id="user-a", config_rules=rules)
    in_b = ToolHooks(session_id="session-b", user_id="user-a", config_rules=rules)
    command = {"command": "echo ok"}

    assert await _answer_always(in_a, "bash", command, ToolContext(project_id="project-a")) is None

    assert await in_a.authorize_tool("bash", command, ctx=ToolContext(project_id="project-a"),
                                     check_only=True) is None
    elsewhere = await in_b.authorize_tool("bash", command, ctx=ToolContext(project_id="project-b"),
                                          check_only=True)
    assert elsewhere is not None and elsewhere.metadata["approval_required"] is True
    assert durable_grants == [("user-a", "project-a", "none", "bash", "*")]


@pytest.mark.asyncio
async def test_an_always_allow_on_a_secret_file_answers_only_that_file(durable_grants):
    hooks = ToolHooks(session_id="session-a", user_id="user-a",
                      config_rules=_get_permission_rules(SimpleNamespace(permission={})))
    ctx = ToolContext(project_id="project-a")

    assert await _answer_always(hooks, "read", {"file_path": "/workspace/.env"}, ctx) is None

    assert await hooks.authorize_tool("read", {"file_path": "/workspace/.env"}, ctx=ctx,
                                      check_only=True) is None
    for other in ("/workspace/.ssh/id_ed25519", "/workspace/config/credentials.json", "/workspace/.env.local"):
        refused = await hooks.authorize_tool("read", {"file_path": other}, ctx=ctx, check_only=True)
        assert refused is not None and refused.metadata["approval_required"] is True, other
    assert durable_grants == [("user-a", "project-a", "none", "read", "/workspace/.env")]


@pytest.mark.asyncio
async def test_an_always_allow_on_a_secret_glob_is_not_remembered_as_a_pattern(durable_grants):
    hooks = ToolHooks(session_id="session-a", user_id="user-a",
                      config_rules=_get_permission_rules(SimpleNamespace(permission={})))
    ctx = ToolContext(project_id="project-a")
    command = {"command": "ls .env*"}

    assert await _answer_always(hooks, "bash", command, ctx) is None

    piggyback = await hooks.authorize_tool("bash", {"command": "ls .env* ; cat credentials.json"}, ctx=ctx,
                                           check_only=True)
    assert piggyback is not None and piggyback.metadata["approval_required"] is True
    assert durable_grants == []


@pytest.mark.asyncio
async def test_an_account_wide_grant_stored_before_project_scoping_still_answers():
    permission_mod._approved[ACCOUNT_WIDE] = [Rule(permission="bash", pattern="*", action="allow")]
    hooks = ToolHooks(session_id="session-b", user_id="user-a",
                      config_rules=[Rule(permission="bash", pattern="*", action="ask")])

    assert await hooks.authorize_tool("bash", {"command": "echo ok"}, ctx=ToolContext(project_id="project-b"),
                                      check_only=True) is None


def _desktop_client(desktop_id: str = "ecd-desktop-a"):
    """A sandbox client bound to a user's own cloud desktop (``SandboxClient.desktop_id``)."""
    return SimpleNamespace(desktop_id=desktop_id)


@pytest.mark.asyncio
async def test_an_always_allow_in_one_execution_space_kind_does_not_answer_another(durable_grants):
    hooks = ToolHooks(session_id="session-a", user_id="user-a",
                      config_rules=[Rule(permission="bash", pattern="*", action="ask")])
    command = {"command": "echo ok"}
    sandbox = ToolContext(project_id="project-a", sandbox=SimpleNamespace(desktop_id=""))
    desktop = ToolContext(project_id="project-a", sandbox=_desktop_client())

    assert await _answer_always(hooks, "bash", command, sandbox) is None

    assert await hooks.authorize_tool("bash", command, ctx=sandbox, check_only=True) is None
    for other in (desktop, ToolContext(project_id="project-a")):
        refused = await hooks.authorize_tool("bash", command, ctx=other, check_only=True)
        assert refused is not None and refused.metadata["approval_required"] is True
    assert durable_grants == [("user-a", "project-a", "sandbox", "bash", "*")]

    # A desktop grant answers the next call on any desktop of the project, not the sandbox's.
    durable_grants.clear()
    permission_mod._approved.clear()
    assert await _answer_always(hooks, "bash", command, desktop) is None
    another_desktop = ToolContext(project_id="project-a", sandbox=_desktop_client("ecd-desktop-b"))
    assert await hooks.authorize_tool("bash", command, ctx=another_desktop, check_only=True) is None
    refused = await hooks.authorize_tool("bash", command, ctx=sandbox, check_only=True)
    assert refused is not None and refused.metadata["approval_required"] is True
    assert durable_grants == [("user-a", "project-a", "desktop", "bash", "*")]


@pytest.fixture
async def permission_database(tmp_path):
    from db.base import Base, close_engine, init_engine

    await close_engine()
    engine = init_engine(f"sqlite+aiosqlite:///{tmp_path / 'permissions.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield
    await close_engine()


@pytest.mark.asyncio
async def test_rows_stored_before_a_scope_existed_keep_answering(permission_database):
    """A row without a project answers in every project; one without a kind, in every kind of its project."""
    from datetime import datetime, timezone

    from db.base import get_db_session
    from db.models.permission import PermissionRule

    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add_all([
            PermissionRule(id="before-projects", user_id="user-a", project_id=None, permission="bash",
                           pattern="*", action="allow", created_at=now),
            PermissionRule(id="before-kinds", user_id="user-a", project_id="project-a", permission="web_fetch",
                           pattern="*", action="allow", created_at=now),
            PermissionRule(id="scoped", user_id="user-a", project_id="project-a", execution_space_kind="desktop",
                           permission="todowrite", pattern="*", action="allow", created_at=now),
        ])
    await permission_mod.load_persisted_rules("user-a")
    hooks = ToolHooks(session_id="session-b", user_id="user-a", config_rules=[
        Rule(permission=tool, pattern="*", action="ask") for tool in ("bash", "web_fetch", "todowrite")])

    async def answered(tool_id, args, ctx):
        return await hooks.authorize_tool(tool_id, args, ctx=ctx, check_only=True) is None

    desktop_a = ToolContext(project_id="project-a", sandbox=_desktop_client())
    desktop_b = ToolContext(project_id="project-b", sandbox=_desktop_client())
    bare_a = ToolContext(project_id="project-a")
    fetch, todo = {"url": "https://example.com/"}, {"todos": []}
    assert await answered("bash", {"command": "echo ok"}, desktop_b)
    assert await answered("bash", {"command": "echo ok"}, ToolContext())
    assert await answered("web_fetch", fetch, bare_a) and await answered("web_fetch", fetch, desktop_a)
    assert not await answered("web_fetch", fetch, desktop_b)
    assert await answered("todowrite", todo, desktop_a)
    assert not await answered("todowrite", todo, bare_a)
    assert not await answered("todowrite", todo, desktop_b)
