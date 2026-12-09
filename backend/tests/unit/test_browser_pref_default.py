"""The cloud desktop's Chrome is the default browser; auto/remote are opt-in."""
from unittest.mock import AsyncMock

from session import browser_pref


async def test_unset_preference_means_the_cloud_browser(monkeypatch):
    monkeypatch.setattr(browser_pref, "PgPreferenceRepo", lambda: type("R", (), {"get": AsyncMock(return_value=None)})())
    assert await browser_pref.get_browser_mode("u1") == "local"
    assert browser_pref.DEFAULT_MODE == "local" and browser_pref.MODES[0] == "local"
    assert browser_pref.relay_mode("local") == "local"


async def test_stored_auto_is_still_honoured(monkeypatch):
    repo = type("R", (), {"get": AsyncMock(return_value={"extra": {"browser_mode": "auto"}})})()
    monkeypatch.setattr(browser_pref, "PgPreferenceRepo", lambda: repo)
    assert await browser_pref.get_browser_mode("u1") == "auto"


async def test_browser_mode_reports_actual_cloud_fallback_and_separate_profiles(monkeypatch):
    from tool.builtin.browser_mode import BrowserModeArgs, execute
    from tool.framework.tool import ToolContext

    monkeypatch.setattr("tool.builtin.browser_mode.get_browser_mode", AsyncMock(return_value="remote"))
    monkeypatch.setattr("sandbox.browser.browser_status", AsyncMock(return_value={"relay": {"mode": "launch"}, "presentation": "headless"}))
    result = await execute(BrowserModeArgs(), ToolContext(user_id="u"))
    assert result.metadata == {"mode": "remote", "relay_mode": "extension", "effective_mode": "local"}
    assert "Effective browser is 'local'" in result.output
    assert "isolated profile" in result.output

    monkeypatch.setattr("tool.builtin.browser_mode.get_browser_mode", AsyncMock(return_value="local"))
    monkeypatch.setattr("sandbox.browser.browser_status", AsyncMock(return_value={"chrome": {"Browser": "Chrome"}}))
    result = await execute(BrowserModeArgs(), ToolContext(user_id="u"))
    assert result.metadata["effective_mode"] is None and "own login sessions" in result.output

    for connected in (False, True):
        relay = {"mode": "extension", "extensionConnected": connected}
        monkeypatch.setattr("sandbox.browser.browser_status", AsyncMock(return_value={"relay": relay}))
        result = await execute(BrowserModeArgs(), ToolContext(user_id="u"))
        assert result.metadata["effective_mode"] == ("extension" if connected else None)
        assert ("disconnected" in result.output) is (not connected)


async def test_browser_mode_incomplete_set_is_a_tool_error():
    from tool.builtin.browser_mode import BrowserModeArgs, execute
    from tool.framework.tool import ToolContext

    result = await execute(BrowserModeArgs(action="set"), ToolContext(user_id="u"))
    assert result.metadata["error"] == "missing_mode"
