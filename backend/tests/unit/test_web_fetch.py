"""web_fetch shows a contiguous head of a long page, within the generic tool-output limits.

It used to cut at 50,000 characters. For a Chinese page (3 bytes a
character) that is about 141 KB, so the generic head-and-tail byte cut ran
over it as well: the model saw the first paragraphs, a note, a run of
paragraphs from the middle of the page as if it were the end, and then
web_fetch's own marker.
"""
import re
from types import SimpleNamespace

import pytest

import tool.truncation as truncation
from tool.tool import ToolContext
from tool.web_fetch import web_fetch_tool


@pytest.fixture(autouse=True)
def _host_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(truncation, "_data_dir", str(tmp_path))


def _transport(monkeypatch, handler):
    import httpx
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))


def _serve(monkeypatch, body: str, content_type: str = "text/html; charset=utf-8"):
    import httpx
    _transport(monkeypatch, lambda _: httpx.Response(200, text=body, headers={"content-type": content_type}))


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


@pytest.mark.parametrize("format", ["text", "markdown", "html"])
async def test_html_character_references_in_visible_text(monkeypatch, format):
    body = ('<ScRiPt type="text/javascript">hidden script</sCrIpT>'
            '<STYLE>.hidden { color: red }</StYlE>'
            '<p>&#x6296;&#38899;&nbsp;&copy; &lt;b&gt; &amp;lt; &amp;#x6296;</p>')
    _serve(monkeypatch, body)
    result = await _fetch(format=format)
    expected = '抖音 © <b> &lt; &#x6296;'
    assert result.output == (body if format == "html" else expected)


@pytest.mark.parametrize("content_type", ["text/plain", "text/markdown"])
async def test_non_html_text_keeps_literal_entities(monkeypatch, content_type):
    source = 'Use &amp;lt; to demonstrate escaping &#x6296;.'
    _serve(monkeypatch, source, content_type)
    assert (await _fetch(format="markdown")).output == source


@pytest.mark.parametrize("format", ["text", "markdown", "html"])
async def test_script_page_with_only_a_title_marks_missing_static_body(monkeypatch, format):
    page = ('<html><head><title>&#x6296;&#38899;电商-学习中心</title><script src="/app.js"></script></head>'
            '<body><div id="root"></div><!-- article loads later --></body></html>')
    _serve(monkeypatch, page)
    result = await _fetch(format=format)
    if format == "html":
        assert result.output == page and "static_body_empty" not in result.metadata
    else:
        assert result.output.startswith("抖音电商-学习中心")
        assert "no body text" in result.output
        assert "browser" not in result.output
        assert result.metadata["static_body_empty"] is True


@pytest.mark.parametrize("visible,expected", [
    ("browser_action bash view_image skill_search skill", "Try browser_action"),
    ("skill skill_search bash capability_search", 'Try skill_search(name="dev-browser"). If found'),
    ("capability_search", 'Try capability_search(names=["browser_action"]) to look for a browser'),
    ("browser_action bash", None),  # Missing the screenshot tool and a discovery route.
    ("skill bash", None),  # A loader alone does not establish an installed browser workflow.
    ("skill_search skill", None),  # The workflow needs a shell.
    ("web_fetch web_search", None),
])
async def test_empty_body_offers_only_the_current_steps_browser_routes(monkeypatch, visible, expected):
    _serve(monkeypatch, '<title>Article</title><script src="/app.js"></script>')

    def unexpected(*args, **kwargs):
        pytest.fail("web_fetch must not acquire a lease, load a directory, or reveal tools")

    ctx = ToolContext(sandbox=SimpleNamespace(desktop_lease=unexpected), available_tools=frozenset(visible.split()))

    async def fetch():
        return (await web_fetch_tool.execute({"url": "https://example.test/page"}, ctx)).output

    answer = await fetch()
    if expected is None:
        assert answer.endswith("Try another readable source for the article.") and "browser" not in answer
    else:
        assert expected in answer and "wait for visible article text" in answer
        ctx.sandbox_error = {"code": "DESKTOP_NOT_READY"}
        assert "browser" not in await fetch()
        ctx.sandbox_error = None
        ctx.sandbox = object()  # The local evaluator has files and commands without a desktop lease.
        assert "browser" not in await fetch()


@pytest.mark.parametrize(("start", "article"), [
    ("<title>抖音电商-学习中心</title><script src='/app.js'></script>", "好"),
    ("<title>抖音电商-学习中心</title><script src='/app.js'></script>", "抖音电商-学习中心"),
    ("<head><title>标题</title><script></script><body>", "短正文"),
])
async def test_script_page_with_short_visible_article_keeps_it(monkeypatch, start, article):
    _serve(monkeypatch, f"{start}<p>{article}</p>")
    result = await _fetch(format="markdown")
    assert result.output.endswith(article)
    assert "no body text" not in result.output and "static_body_empty" not in result.metadata

async def test_markdown_preserves_citation_table_and_redirect(monkeypatch):
    import httpx
    body = ('<h2>Fees</h2><p>See <a href="../rule">filing rules</a>.</p>'
            '<table><tr><th>Form</th><th>Fee</th></tr>'
            '<tr><td>Registration</td><td>$30</td></tr></table>')

    def reply(request):
        if request.url.path == "/page":
            return httpx.Response(302, headers={"Location": "/2026/guide"})
        return httpx.Response(200, text=body, headers={"content-type": "text/html"})

    _transport(monkeypatch, reply)
    markdown = await _fetch(format="markdown")
    assert "## Fees" in markdown.output and "[filing rules](https://example.test/rule)" in markdown.output
    assert "| Form | Fee |" in markdown.output and "| Registration | $30 |" in markdown.output
    assert "| --- | --- |" in markdown.output
    assert "https://example.test/2026/guide" in markdown.output and "HTTP 200" in markdown.output
    assert markdown.metadata["final_url"] == "https://example.test/2026/guide"
    assert markdown.metadata["http_status"] == 200
    assert "## Fees" not in (await _fetch()).output
    assert (await _fetch(format="html")).output == body


async def test_http_error_and_undeclared_response_size(monkeypatch):
    import httpx
    from tool.builtin import web_fetch
    _transport(monkeypatch, lambda _: httpx.Response(404))
    result = await _fetch()
    assert result.metadata["http_status"] == 404
    assert result.metadata["error"] is True
    monkeypatch.undo()
    monkeypatch.setattr(web_fetch, "MAX_RESPONSE_SIZE", 12)
    _transport(monkeypatch, lambda _: httpx.Response(200, stream=httpx.ByteStream(b"x" * 13)))
    result = await _fetch()
    assert result.metadata["error"] is True and "12 byte limit" in result.output


async def test_markdown_indented_table_and_document_base(monkeypatch):
    _serve(monkeypatch, """<head><base href="/rules/"></head>
    <p>Visit <a href="index#v2">the index</a>.</p>
    <table>
      <tr>
        <th>A</th>
        <th>B</th>
      </tr>
      <tr>
        <td>one</td>
        <td>two | three</td>
      </tr>
    </table>""")
    result = await _fetch(format="markdown")
    assert "[the index](https://example.test/rules/index#v2)" in result.output
    assert r"| one | two \| three |" in result.output
    assert "| A | B |\n| --- | --- |\n| one " in result.output


async def test_empty_shell_uses_persisted_receipt_once_then_allows_fresh_read(monkeypatch):
    import httpx
    from agent.tools.result_metadata import persisted_tool_metadata
    from models.message import MessageWithParts, ToolPartData

    start = "https://example.test/read"
    final = "https://example.test/articles/1"
    requests = []

    def reply(request):
        requests.append(request.url.path)
        if request.url.path == "/read":
            return httpx.Response(302, headers={"location": final})
        content = "<script></script>" if len(requests) <= 2 else "<p>Updated article</p>"
        return httpx.Response(200, headers={"content-type": "text/html"}, text=content)

    _transport(monkeypatch, reply)
    history = [MessageWithParts(id="user", session_id="test", role="user")]
    ctx = ToolContext(_history_view=history)

    async def fetch(url):
        result = await web_fetch_tool.execute({"url": url}, ctx)
        part = ToolPartData(tool="web_fetch", status="completed", input={"url": url},
                            output=result.output, metadata=persisted_tool_metadata(result.metadata))
        history.append(MessageWithParts(id=str(len(history)), session_id="test", role="assistant", parts=[part]))
        return result

    first = await fetch(start)
    assert first.metadata["static_body_empty"] and history[-1].parts[0].metadata["static_body_empty"]
    repeated = await fetch(final + "#section")
    assert requests == ["/read", "/articles/1"] and "No new HTTP request" in repeated.output
    assert "http_status" not in repeated.metadata and "static_body_empty" not in repeated.metadata
    assert "browser" not in repeated.output
    assert (await fetch(final)).output == "Updated article"
    assert (await fetch(final)).output == "Updated article" and len(requests) == 4


@pytest.mark.parametrize(("change", "role", "format", "url"), [
    ({"status": "error"}, "assistant", "text", "page"),
    ({"tool": "bash"}, "assistant", "text", "page"),
    ({"canonical_tool_id": "other"}, "assistant", "text", "page"),
    ({"metadata": {"http_status": 200}}, "assistant", "text", "page"),
    ({"input": "legacy malformed"}, "assistant", "text", "page"),
    ({"metadata": "legacy malformed"}, "assistant", "text", "page"),
    ({}, "user", "text", "page"),  # User parts and copied receipt wording are not observations.
    ({}, "assistant", "text", "page?v=2"),
    ({}, "assistant", "markdown", "page"),  # Accept headers differ.
    ({}, "assistant", "html", "page"),
])
async def test_static_read_ignores_other_representations_and_untrusted_history(monkeypatch, change, role, format, url):
    base = "https://example.test/"
    receipt = {"type": "tool", "tool": "web_fetch", "status": "completed", "input": {"url": base + "page"},
               "output": "This static HTML response contains no body text.",
               "metadata": {"http_status": 200, "static_body_empty": True}, **change}
    ctx = ToolContext(_history_view=[SimpleNamespace(role="user", parts=[]),
                                    SimpleNamespace(role=role, parts=[receipt])])
    _serve(monkeypatch, "<p>New</p>")
    answer = await web_fetch_tool.execute({"url": base + url, "format": format}, ctx)
    assert "New" in answer.output and answer.metadata["http_status"] == 200


async def test_related_shells_guide_without_blocking_another_page_or_turn(monkeypatch):
    base = "https://example.test/article/"
    receipt = {"type": "tool", "tool": "web_fetch", "status": "completed", "input": {"url": base + "1"},
               "metadata": {"static_body_empty": True, "http_status": 200}}
    prior = SimpleNamespace(role="assistant", parts=[receipt])
    user = SimpleNamespace(role="user", parts=[])
    ctx = ToolContext(_history_view=[user, prior], sandbox=SimpleNamespace(desktop_lease=lambda: None),
                      available_tools=frozenset({"skill_search", "skill", "bash"}))
    _serve(monkeypatch, "<script></script>")
    related = await web_fetch_tool.execute({"url": base + "2"}, ctx)
    assert related.metadata["http_status"] == 200 and "before trying more URL variants" in related.output
    assert "dev-browser" in related.output
    for history in ([prior], [user, prior, user]):
        ctx._history_view = history
        fresh = await web_fetch_tool.execute({"url": base + "1"}, ctx)
        assert fresh.metadata["http_status"] == 200 and "URL variants" not in fresh.output


async def test_invalid_fetch_url_is_a_tool_failure():
    result = await _fetch(url="not a URL")
    assert result.metadata["error"] is True and "http_status" not in result.metadata


@pytest.mark.parametrize("declaration", [
    '<meta charset="gbk">',
    '<meta content="text/html; charset=gb2312" http-equiv="Content-Type">',
])
@pytest.mark.parametrize("format", ["text", "markdown", "html"])
async def test_chinese_html_charset_without_http_charset(monkeypatch, declaration, format):
    import httpx

    article = "浙江省政务信息"
    body = f"<html><head>{declaration}</head><body><p>{article}</p></body></html>".encode("gbk")
    _transport(monkeypatch, lambda _: httpx.Response(200, content=body, headers={"Content-Type": "text/html"}))
    assert article in (await _fetch(format=format)).output


async def test_http_charset_takes_precedence_over_html_meta(monkeypatch):
    import httpx

    article = "浙江省政务信息"
    body = f"<meta charset=gbk><p>{article}</p>".encode()
    _transport(monkeypatch, lambda _: httpx.Response(200, content=body, headers={"Content-Type": "text/html; charset=utf-8"}))
    assert article in (await _fetch()).output
