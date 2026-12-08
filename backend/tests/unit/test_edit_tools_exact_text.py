"""Editing tools write back the file's exact text, never the read tool's display (plan defect 11).

The tools run against the real Action Server app (container/action_server.py)
through the sandbox client, with files in a temporary directory.
"""
import httpx
import pytest
from starlette.responses import JSONResponse

from sandbox.client import SandboxClient
from tests.unit.test_action_server_desktop_lease import server
from tool.builtin.apply_patch import apply_patch_tool
from tool.builtin.edit import edit_tool
from tool.builtin.multiedit import multiedit_tool
from tool.framework.tool import ToolContext

LONG = "<svg>" + "x" * 5000 + "</svg>"


class WithoutReadText:
    """An Action Server image built before /read_text: FastAPI's own 404 for the route."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/read_text":
            return await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
        return await self.app(scope, receive, send)


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "SESSION_API_KEY", "fixture-key")
    monkeypatch.setattr(server, "_resource_gate", None)

    async def nothing(*_args, **_kwargs):
        return None

    # Formatters, diagnostics and stat would run commands on this machine.
    monkeypatch.setattr("lsp.format.auto_format", nothing)
    monkeypatch.setattr("lsp.diagnostics.run_diagnostics", nothing)
    monkeypatch.setattr(SandboxClient, "modification_time", nothing)

    def connect(*, current_image=True):
        client = SandboxClient("desktop.invalid", 80, "fixture-key", reuse_connections=True)
        client._transport = httpx.ASGITransport(app=server.app if current_image else WithoutReadText(server.app))
        return ToolContext(session_id="exact-text", workdir=str(tmp_path), sandbox=client)

    return connect, tmp_path


@pytest.mark.parametrize("current_image", [True, False], ids=["read_text", "older_image"])
async def test_edit_elsewhere_keeps_a_long_line_or_refuses(desktop, current_image):
    connect, root = desktop
    target = root / "page.html"
    target.write_text(f"<title>old</title>\n{LONG}\n", encoding="utf-8")
    result = await edit_tool.execute({"file_path": str(target), "old_string": "old", "new_string": "new"},
                                     connect(current_image=current_image))
    if current_image:
        assert not result.metadata.get("error"), result.output
        assert target.read_text(encoding="utf-8") == f"<title>new</title>\n{LONG}\n"
    else:
        assert result.metadata["error"] and "2,000 characters" in result.output
        assert target.read_text(encoding="utf-8") == f"<title>old</title>\n{LONG}\n"


@pytest.mark.parametrize("current_image", [True, False], ids=["read_text", "older_image"])
async def test_multiedit_and_patch_never_write_back_a_clipped_line(desktop, current_image):
    connect, root = desktop
    target = root / "data.json"
    original = f'{{"a": 1,\n"blob": "{LONG}"}}\n'
    target.write_text(original, encoding="utf-8")
    ctx = connect(current_image=current_image)
    multi = await multiedit_tool.execute(
        {"file_path": str(target), "edits": [{"old_string": '"a": 1', "new_string": '"a": 2'}]}, ctx)
    patch = await apply_patch_tool.execute({"patch": (
        f"*** Begin Patch\n*** Update File: {target}\n-{{\"a\": 2,\n+{{\"a\": 3,\n*** End Patch")}, ctx)
    if current_image:
        assert not multi.metadata.get("error") and not patch.metadata.get("error"), (multi.output, patch.output)
        assert target.read_text(encoding="utf-8") == original.replace('"a": 1', '"a": 3')
    else:
        assert multi.metadata["error"] and patch.metadata["error"]
        assert target.read_text(encoding="utf-8") == original


async def test_older_image_still_edits_files_its_display_read_returns_whole(desktop):
    connect, root = desktop
    target = root / "notes.txt"
    target.write_text("first\nsecond\n", encoding="utf-8")
    result = await edit_tool.execute({"file_path": str(target), "old_string": "second", "new_string": "2nd"},
                                     connect(current_image=False))
    assert not result.metadata.get("error"), result.output
    assert target.read_text(encoding="utf-8") == "first\n2nd\n"


@pytest.mark.parametrize("current_image", [True, False], ids=["read_text", "older_image"])
async def test_a_file_that_is_not_utf8_is_refused_untouched(desktop, current_image):
    connect, root = desktop
    target = root / "latin1.txt"
    original = "café = 1\nother = 2\n".encode("latin-1")
    target.write_bytes(original)
    result = await edit_tool.execute({"file_path": str(target), "old_string": "other = 2", "new_string": "other = 3"},
                                     connect(current_image=current_image))
    assert result.metadata["error"] and "UTF-8" in result.output
    assert target.read_bytes() == original


async def test_crlf_files_keep_their_line_endings(desktop):
    connect, root = desktop
    target = root / "windows.txt"
    target.write_bytes(b"one\r\ntwo\r\nthree\r\n")
    result = await edit_tool.execute({"file_path": str(target), "old_string": "two", "new_string": "2\nand a half"},
                                     connect())
    assert not result.metadata.get("error"), result.output
    assert target.read_bytes() == b"one\r\n2\r\nand a half\r\nthree\r\n"
