"""web_fetch shows a contiguous head of a long page, within the generic tool-output limits.

It used to cut at 50,000 characters. For a Chinese page (3 bytes a
character) that is about 141 KB, so the generic head-and-tail byte cut ran
over it as well: the model saw the first paragraphs, a note, a run of
paragraphs from the middle of the page as if it were the end, and then
web_fetch's own marker.
"""
import re

import pytest

import tool.truncation as truncation
from tool.tool import ToolContext
from tool.web_fetch import web_fetch_tool


@pytest.fixture(autouse=True)
def _host_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(truncation, "_data_dir", str(tmp_path))


class _Response:
    status_code = 200

    def __init__(self, text: str, content_type: str):
        self.text = text
        self.headers = {"content-type": content_type}

    def raise_for_status(self):
        return None


def _serve(monkeypatch, body: str, content_type: str = "text/html; charset=utf-8"):
    import httpx

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def get(self, _url, headers=None):
            return _Response(body, content_type)

    monkeypatch.setattr(httpx, "AsyncClient", Client)


def _paragraphs(count: int) -> str:
    return "".join(f"<p>第{i:04d}段：这是一段用于测试网页抓取截断的中文内容，长度与常见网页段落相近。</p>"
                   for i in range(count))


async def _fetch(**args):
    return await web_fetch_tool.execute({"url": "https://example.test/page", **args}, ToolContext())


async def test_a_long_chinese_page_keeps_a_contiguous_head(monkeypatch):
    _serve(monkeypatch, _paragraphs(2500))
    result = await _fetch()

    shown = [int(n) for n in re.findall(r"第(\d{4})段", result.output)]
    assert shown == list(range(len(shown))), "the paragraphs shown must be the page's first ones, in order"
    assert 0 < len(shown) < 2500
    # web_fetch's own marker ends the result; the generic cut never ran.
    assert re.search(r"\.\.\. \(content truncated: the first \d+ of \d+ bytes are shown\)$", result.output)
    assert "omitted from the middle" not in result.output
    assert len(result.output.encode()) <= truncation.MAX_BYTES
    assert result.output.count("\n") + 1 <= truncation.MAX_LINES
    assert result.metadata["truncated"] is True


async def test_a_page_with_many_short_lines_stays_within_the_line_limit(monkeypatch):
    _serve(monkeypatch, "\n".join(f"row {i}" for i in range(5000)), content_type="text/plain")
    result = await _fetch()

    shown = [int(n) for n in re.findall(r"^row (\d+)$", result.output, flags=re.MULTILINE)]
    assert shown == list(range(len(shown)))
    assert result.output.count("\n") + 1 <= truncation.MAX_LINES
    assert "omitted from the middle" not in result.output
    assert result.metadata["truncated"] is True


async def test_a_short_page_is_returned_whole(monkeypatch):
    _serve(monkeypatch, _paragraphs(20))
    result = await _fetch()
    assert re.findall(r"第(\d{4})段", result.output) == [f"{i:04d}" for i in range(20)]
    assert "truncated" not in result.output
    assert result.metadata["truncated"] is False
