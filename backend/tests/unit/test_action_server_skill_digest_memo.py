"""B5: the Action Server reuses an unchanged Skill package's digest (container/action_server.py).

/catalog and /catalog/version used to read and hash every file of every Skill
on every request, even to answer 304. A digest is now reused while the
package's stat signature is unchanged; files modified in the last two seconds
are always reread (git's "racy" rule), so an edit is still seen on the next
request. The response bytes do not change.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
import types
from pathlib import Path

import pytest
from starlette.requests import Request

ACTION_SERVER = Path(__file__).resolve().parents[3] / "container" / "action_server.py"
sys.modules.setdefault("psutil", types.SimpleNamespace())
if "sse_starlette.sse" not in sys.modules:
    sse_package = types.ModuleType("sse_starlette")
    sse_module = types.ModuleType("sse_starlette.sse")
    sse_module.EventSourceResponse = type("EventSourceResponse", (), {})
    sys.modules["sse_starlette"] = sse_package
    sys.modules["sse_starlette.sse"] = sse_module
_SPEC = importlib.util.spec_from_file_location("openbox_digest_memo_action_server_test", ACTION_SERVER)
assert _SPEC and _SPEC.loader
action_server = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(action_server)


def _request(etag: str = "") -> Request:
    headers = [(b"if-none-match", etag.encode("ascii"))] if etag else []
    return Request({"type": "http", "method": "GET", "path": "/catalog", "headers": headers})


def _age(path: Path, seconds: float = 60.0) -> None:
    """Make every file under ``path`` older than the racy window."""
    past = time.time() - seconds
    for item in [path, *path.rglob("*")]:
        os.utime(item, (past, past))


@pytest.fixture
def server(monkeypatch, tmp_path):
    skills = tmp_path / "skills"
    builtin = tmp_path / "builtin"
    skills.mkdir()
    builtin.mkdir()
    monkeypatch.setattr(action_server, "SKILLS_DIR", skills)
    monkeypatch.setattr(action_server, "BUILTIN_SKILLS_DIR", builtin)
    monkeypatch.setattr(action_server, "MCP_CONFIG_PATH", tmp_path / "mcp.json")
    monkeypatch.setattr(action_server, "mcp_manager", action_server.ContainerMcpManager())
    monkeypatch.setattr(action_server, "_skill_digest_memo", action_server.OrderedDict())
    monkeypatch.setattr(action_server, "_SKILL_DIGEST_MEMO_ENABLED", True)
    hashed: list[str] = []
    real = action_server._hash_skill_package

    def counting(files):
        hashed.append(",".join(relative.as_posix() for relative, _resolved, _info in files))
        return real(files)

    monkeypatch.setattr(action_server, "_hash_skill_package", counting)
    package = skills / "sample"
    package.mkdir()
    (package / "SKILL.md").write_text("---\nname: sample\ndescription: d\n---\nbody", encoding="utf-8")
    (package / "script.py").write_text("print('v1')", encoding="utf-8")
    return action_server, package, hashed


async def _generation(server_module) -> tuple[str, str]:
    response = await server_module.get_catalogue_projection(_request())
    return json.loads(response.body)["skills_generation"], response.headers["etag"]


@pytest.mark.asyncio
async def test_an_unchanged_settled_package_is_not_hashed_again(server):
    module, package, hashed = server
    _age(package)
    first = await _generation(module)
    assert len(hashed) == 1
    second = await _generation(module)
    version = await module.get_catalogue_version(_request())
    assert second == first
    assert json.loads(version.body)["skills_generation"] == first[0]
    assert len(hashed) == 1
    assert (await module.get_catalogue_projection(_request(first[1]))).status_code == 304


@pytest.mark.asyncio
async def test_same_size_edits_inside_the_racy_window_are_reread(server):
    module, package, hashed = server
    first = await _generation(module)  # files are fresh: hashed, not remembered
    (package / "script.py").write_text("print('v2')", encoding="utf-8")  # same size
    second = await _generation(module)
    assert second[0] != first[0]
    assert len(hashed) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["resize", "add", "remove", "touch"])
async def test_a_settled_package_is_rehashed_after_any_change(server, change):
    module, package, hashed = server
    (package / "notes.md").write_text("notes", encoding="utf-8")
    _age(package)
    before = await _generation(module)
    if change == "resize":
        (package / "script.py").write_text("print('version two')", encoding="utf-8")
    elif change == "add":
        (package / "extra.txt").write_text("x", encoding="utf-8")
    elif change == "remove":
        (package / "notes.md").unlink()
    else:
        (package / "script.py").write_text("print('v9')", encoding="utf-8")  # same size, new mtime
        _age(package, seconds=30.0)
    after = await _generation(module)
    assert len(hashed) == 2
    assert after[0] != before[0]


@pytest.mark.asyncio
async def test_memo_and_rescan_publish_identical_projections(server, monkeypatch):
    module, package, _hashed = server
    _age(package)
    await _generation(module)
    remembered = await module.get_catalogue_projection(_request())
    monkeypatch.setattr(module, "_SKILL_DIGEST_MEMO_ENABLED", False)
    rescanned = await module.get_catalogue_projection(_request())
    assert remembered.body == rescanned.body
    assert remembered.headers["etag"] == rescanned.headers["etag"]


@pytest.mark.asyncio
async def test_switched_off_every_request_hashes_again(server, monkeypatch):
    module, package, hashed = server
    monkeypatch.setattr(module, "_SKILL_DIGEST_MEMO_ENABLED", False)
    _age(package)
    await _generation(module)
    await _generation(module)
    assert len(hashed) == 2


@pytest.mark.asyncio
async def test_a_remembered_digest_expires(server, monkeypatch):
    module, package, hashed = server
    _age(package)
    await _generation(module)
    monkeypatch.setattr(module, "_SKILL_DIGEST_MAX_AGE_SECONDS", 0.0)
    await _generation(module)
    assert len(hashed) == 2


async def test_invocation_flags_projected_without_skill_body(server):
    from skill.invocation import catalogue_policy
    module, package, _ = server
    (package / "SKILL.md").write_text(
        '---\nname: sample\ndescription: d\ndisable-model-invocation: "On"\nuser-invocable: false\n---\nprivate body')
    projection = await module.get_catalogue_projection(_request())
    row, = json.loads(projection.body)["skills"]
    assert "private body" not in str(row)
    assert catalogue_policy(row) == {"model_invocable": False, "user_invocable": False}
