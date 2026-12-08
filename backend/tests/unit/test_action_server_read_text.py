"""/read_text returns a file's exact text, and the sandbox client reads it or refuses (plan defect 11)."""
import httpx
import pytest

from sandbox import client as sandbox_client
from sandbox.client import SandboxClient
from tests.unit.test_action_server_desktop_lease import server
from tests.unit.test_edit_tools_exact_text import WithoutReadText

LONG = "y" * 5016


@pytest.fixture
def connect(monkeypatch):
    monkeypatch.setattr(server, "SESSION_API_KEY", "fixture-key")
    monkeypatch.setattr(server, "_resource_gate", None)
    failed = []

    async def request_failed(sandbox):
        failed.append(sandbox)

    monkeypatch.setattr("sandbox.resource_operation.request_failed", request_failed)

    def connect(*, current_image=True):
        client = SandboxClient("desktop.invalid", 80, "fixture-key", reuse_connections=True)
        client._transport = httpx.ASGITransport(app=server.app if current_image else WithoutReadText(server.app))
        return client

    connect.failed = failed
    return connect


async def post(path):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://desktop") as client:
        return await client.post("/read_text", json={"path": str(path)}, headers={"X-API-Key": "fixture-key"})


async def test_the_endpoint_returns_bytes_as_stored(connect, tmp_path):
    target = tmp_path / "page.html"
    stored = f"﻿line one\r\n{LONG}\r\nno final newline"
    target.write_bytes(stored.encode())
    response = await post(target)
    assert response.status_code == 200
    assert response.json() == {"content": stored, "size": len(stored.encode()), "path": str(target)}


async def test_the_endpoint_refuses_what_it_cannot_return_exactly(connect, tmp_path, monkeypatch):
    (tmp_path / "binary.bin").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe")
    (tmp_path / "big.txt").write_text("z" * 33)
    monkeypatch.setattr(server, "TEXT_READ_LIMIT", 32)
    answers = {name: await post(tmp_path / name) for name in ("binary.bin", "big.txt", "missing.txt", "")}
    assert {name: response.status_code for name, response in answers.items()} == {
        "binary.bin": 415, "big.txt": 413, "missing.txt": 404, "": 400}
    assert answers["missing.txt"].json()["detail"].startswith("File not found: ")


def test_the_isolated_file_worker_serves_it():
    from file_worker import handles
    assert handles("/read_text")


@pytest.mark.parametrize("current_image", [True, False], ids=["read_text", "older_image"])
async def test_definite_answers_do_not_latch_the_resource_operation(connect, tmp_path, current_image):
    client = connect(current_image=current_image)
    (tmp_path / "ok.txt").write_text("a\r\nb\n" if current_image else "a\nb\n")
    assert await client.read_text(str(tmp_path / "ok.txt")) == ("a\r\nb\n" if current_image else "a\nb\n")
    with pytest.raises(FileNotFoundError):
        await client.read_text(str(tmp_path / "missing.txt"))
    (tmp_path / "latin1.txt").write_bytes("café".encode("latin-1"))
    with pytest.raises(ValueError, match="UTF-8"):
        await client.read_text(str(tmp_path / "latin1.txt"))
    assert connect.failed == []


async def test_an_older_image_refuses_a_file_at_its_line_limit(connect, tmp_path, monkeypatch):
    # The display numbers the empty line after a final newline too: "a\nb\n" is three.
    monkeypatch.setattr(sandbox_client, "_DISPLAY_READ_LINES", 4)
    target = tmp_path / "rows.csv"
    target.write_text("a\nb\n")
    assert await connect(current_image=False).read_text(str(target)) == "a\nb\n"
    target.write_text("a\nb\nc\n")
    with pytest.raises(ValueError, match="or more lines"):
        await connect(current_image=False).read_text(str(target))
