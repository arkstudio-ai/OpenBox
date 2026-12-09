"""The model and durable tool receipts must agree about an unavailable image."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.run_fence import LeaseLostError
from core.oss import OssNotConfigured
from tool.builtin.view_image import ViewImageArgs, execute
from tool.framework.tool import ToolContext


@pytest.mark.parametrize("path,stdout,exit_code,storage_error,expected", [
    ("", "", 0, False, "image_path_invalid"),
    ("shot.png", "", 0, True, "image_storage_unavailable"),
    ("shot.png", "", 1, False, "image_unreadable"),
    ("shot.png", "unknown\nimage/png", 0, False, "image_probe_incomplete"),
    ("shot.png", "31", 0, False, "image_probe_incomplete"),
    ("shot.txt", "31\ntext/plain", 0, False, "image_format_unsupported"),
    ("shot.png", "10485761\nimage/png", 0, False, "image_too_large"),
    ("shot.png", "31\nimage/png", 0, False, "image_attachment_failed"),
])
async def test_failed_observation_has_no_asset(monkeypatch, path, stdout, exit_code, storage_error, expected):
    storage = Mock(side_effect=OssNotConfigured("bucket missing") if storage_error else None)
    probe = AsyncMock(return_value=SimpleNamespace(stdout=stdout, stderr="", exit_code=exit_code))
    attach = AsyncMock(side_effect=RuntimeError("https://storage.test/?signature=private"))
    monkeypatch.setattr("core.oss.get_oss", storage)
    monkeypatch.setattr("sandbox.assets.attach_sandbox_image", attach)
    ctx = ToolContext(sandbox=SimpleNamespace(execute=probe))
    result = await execute(ViewImageArgs(file_path=path), ctx)
    assert result.metadata == {"error": True, "failure_code": expected, "observation_complete": False}
    assert "signature" not in result.output
    assert attach.await_count == int(expected == "image_attachment_failed")
    if expected in {"image_path_invalid", "image_storage_unavailable"}:
        probe.assert_not_awaited()


@pytest.mark.parametrize("tool", ["view_image", "share_file"])
async def test_attachment_fence_loss_propagates(monkeypatch, tool):
    from tool.builtin import share_file, view_image

    module, args = ((view_image, ViewImageArgs) if tool == "view_image"
                    else (share_file, share_file.ShareFileArgs))
    probe = AsyncMock(return_value=SimpleNamespace(stdout="31\nimage/png", stderr="", exit_code=0))
    monkeypatch.setattr("core.oss.get_oss", Mock())
    monkeypatch.setattr("sandbox.assets.attach_sandbox_image", AsyncMock(side_effect=LeaseLostError("stale")))
    with pytest.raises(LeaseLostError):
        await module.execute(args(file_path="shot.png"), ToolContext(sandbox=SimpleNamespace(execute=probe)))
