"""web_fetch shows a contiguous head of a long page, within the generic tool-output limits.

It used to cut at 50,000 characters. For a Chinese page (3 bytes a
character) that is about 141 KB, so the generic head-and-tail byte cut ran
over it as well: the model saw the first paragraphs, a note, a run of
paragraphs from the middle of the page as if it were the end, and then
web_fetch's own marker.
"""
import re
import zlib
from types import SimpleNamespace

import pytest

import tool.framework.truncation as truncation
from tool.framework.tool import ToolContext
from tool.builtin.web_fetch import web_fetch_tool
from tool.framework.step_exposure import StepExposure


@pytest.fixture(autouse=True)
def _host_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(truncation, "_data_dir", str(tmp_path))


def _stub_public_dns(monkeypatch):
    """Offline tests: every host name resolves to a public address unless a test says otherwise."""
    import core.public_address as public_address

    async def resolve(host, port):
        return ["93.184.216.34"]
    monkeypatch.setattr(public_address, "_resolve", resolve)


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch):
    _stub_public_dns(monkeypatch)


def _transport(monkeypatch, handler):
    """Requests reach ``handler``; the body of its response arrives as a stream, as from the network.

    A Response built from content is read when it is constructed, and
    web_fetch reads the stream itself.
    """
    import httpx

    class Received(httpx.AsyncByteStream):
        def __init__(self, body: bytes):
            self.body = body

        async def __aiter__(self):
            yield self.body

    def network(request):
        response = handler(request)
        if response.is_stream_consumed:
            return httpx.Response(response.status_code, headers=response.headers,
                                  stream=Received(response.content), request=request)
        return response

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kwargs: client(**{**kwargs, "transport": httpx.MockTransport(network)}))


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
    ("skill skill_search bash capability_search", 'Try capability_search(names=["browser_action", "view_image"])'),
    ("skill skill_search bash", 'Try skill_search(name="dev-browser"). If found'),
    ("capability_search", 'Try capability_search(names=["browser_action", "bash", "view_image"])'),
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


@pytest.mark.parametrize("already_visible", [frozenset(), frozenset({"bash", "view_image"})])
async def test_empty_page_discovery_reveals_the_complete_browser_operation(monkeypatch, already_visible):
    import json
    from agent.tools.exposure import build_eligible_catalog
    from tool.builtin.bash import bash_tool
    from tool.builtin.browser_action import browser_action_tool
    from tool.builtin.view_image import view_image_tool
    from tool.framework.capability_search import CapabilitySearchArgs, execute_capability_search

    _serve(monkeypatch, '<title>Article</title><script src="/app.js"></script>')
    tools = {tool.id: tool for tool in (browser_action_tool, bash_tool, view_image_tool)}
    committed = []
    ctx = ToolContext(
        available_tools=frozenset({"capability_search", "skill", "skill_search"}) | already_visible,
        sandbox=SimpleNamespace(desktop_lease=lambda: None),
        exposure=StepExposure(catalog=build_eligible_catalog(tools),
                              discovery_ids=frozenset(tools) - already_visible,
                              commit_reveal=lambda ids, *_: committed.extend(ids)),
    )
    fetched = await web_fetch_tool.execute({"url": "https://example.test/article"}, ctx)
    suggestion = re.search(r"capability_search\(names=(\[[^\]]*\])\)", fetched.output)
    assert suggestion
    await execute_capability_search(CapabilitySearchArgs(names=json.loads(suggestion[1])), ctx)
    assert set(json.loads(suggestion[1])) == set(committed) == tools.keys() - already_visible


@pytest.mark.parametrize("fallback,expected", [
    ({"skill", "skill_search"}, 'Try skill_search(name="dev-browser")'),
    (set(), "Try another readable source for the article."),
])
@pytest.mark.parametrize("frontier", [frozenset({"browser_action"}), None], ids=["explicit", "catalog-only"])
async def test_empty_page_respects_partial_discovery_frontier(monkeypatch, fallback, expected, frontier):
    _serve(monkeypatch, '<title>Article</title><script src="/app.js"></script>')
    ctx = ToolContext(sandbox=SimpleNamespace(desktop_lease=lambda: None),
                      available_tools=frozenset({"capability_search", "bash"} | fallback),
                      exposure=StepExposure(catalog=SimpleNamespace(entries={"browser_action": object()}),
                                            discovery_ids=frontier))
    fetched = await web_fetch_tool.execute({"url": "https://example.test/article"}, ctx)
    assert expected in fetched.output and "capability_search(" not in fetched.output


@pytest.mark.parametrize("format", ["text", "markdown"])
async def test_template_is_inert_and_cannot_supply_article_text_or_links(monkeypatch, format):
    template = ('<template><base href="/unrendered/"><template><p>Draft price 199</p></template>'
                '<a href="draft">Draft rules</a></template>')
    shell = '<title>Rules</title><script src="/app.js"></script>' + template
    with monkeypatch.context() as patch:
        _serve(patch, shell)
        result = await _fetch(format=format)
    assert result.metadata.get("static_body_empty") is True
    assert "Draft" not in result.output

    page = shell + '<article>Current price 99. <a href="policy">Policy</a></article>'
    _serve(monkeypatch, page)
    result = await _fetch(format=format)
    assert "Current price 99" in result.output and "Draft" not in result.output
    assert "static_body_empty" not in result.metadata
    if format == "markdown":
        assert "[Policy](https://example.test/policy)" in result.output
    assert (await _fetch(format="html")).output == page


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
    _stub_public_dns(monkeypatch)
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
                            output=result.output, metadata=persisted_tool_metadata(result.metadata, web_fetch_tool))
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


@pytest.mark.parametrize("format,media_type", [("text", "application/pdf"), ("markdown", "application/octet-stream")])
async def test_pdf_returns_readable_text_and_final_citation(monkeypatch, format, media_type):
    import httpx
    from tests.support.pdf import pdf_bytes

    def serve(request):
        if request.url.path == "/page":
            return httpx.Response(302, headers={"Location": "/source"})
        return httpx.Response(200, content=pdf_bytes(blank_cover=True), headers={"Content-Type": media_type})
    _transport(monkeypatch, serve)
    result = await _fetch(format=format)
    assert "No entry on Mondays." in result.output and "%PDF-" not in result.output
    assert result.metadata["http_status"] == 200 and result.metadata["final_url"].endswith("/source")
    assert not result.metadata.get("error")


async def test_pdf_with_image_cover_returns_readable_pages_and_identifies_ocr_gap(monkeypatch):
    from io import BytesIO
    import httpx
    from PIL import Image
    from pypdf import PdfReader, PdfWriter
    from core.document_parser import DocumentError, parse_isolated
    from tests.support.pdf import pdf_bytes

    cover, output = BytesIO(), BytesIO()
    Image.new("RGB", (16, 16), "white").save(cover, format="PDF")
    document = PdfWriter()
    document.append(PdfReader(cover))
    document.append(PdfReader(BytesIO(pdf_bytes())))
    document.write(output)
    body = output.getvalue()
    _transport(monkeypatch, lambda _: httpx.Response(200, content=body, headers={"Content-Type": "application/pdf"}))
    result = await _fetch()
    assert "No entry on Mondays." in result.output
    assert "OCR" in result.output and result.metadata["ocr_required_pages"] == [1]
    with pytest.raises(DocumentError, match="document_ocr_required"):
        await parse_isolated(body, "upload.pdf")


@pytest.mark.parametrize("kind,error", [("encrypted", "document_password_protected"), ("scanned", "document_ocr_required"),
                                        ("blank", "document_no_text"), ("broken", "document_parse_failed")])
async def test_unreadable_pdf_fails_with_reason(monkeypatch, kind, error):
    from io import BytesIO
    import httpx
    from PIL import Image
    from pypdf import PdfWriter

    file = BytesIO()
    if kind == "scanned":
        Image.new("RGB", (16, 16), "white").save(file, format="PDF")
    elif kind == "broken":
        file.write(b"%PDF-truncated")
    else:
        pdf = PdfWriter()
        pdf.add_blank_page(200, 200)
        if kind == "encrypted":
            pdf.encrypt("password")
        pdf.write(file)
    _transport(monkeypatch, lambda _: httpx.Response(200, content=file.getvalue(), headers={"Content-Type": "application/pdf"}))
    result = await _fetch()
    assert result.metadata["error"] and result.metadata["error_code"] == error
    assert "%PDF-" not in result.output and (kind != "scanned" or "OCR" in result.output)


@pytest.mark.parametrize("format,media,body", [
    ("html", "application/pdf", b"%PDF-"),
    ("text", "image/jpeg", b"image"),
    ("markdown", "application/octet-stream", b"binary\x00data"),
])
async def test_unrepresentable_media_is_explicit(monkeypatch, format, media, body):
    import httpx
    _transport(monkeypatch, lambda _: httpx.Response(200, content=body, headers={"Content-Type": media}))
    result = await _fetch(format=format)
    assert result.metadata["error"] and result.metadata["http_status"] == 200


async def test_utf16_notice_is_readable(monkeypatch):
    import httpx
    _transport(monkeypatch, lambda _: httpx.Response(200, content="公告".encode("utf-16"), headers={"Content-Type": "text/plain"}))
    assert (await _fetch()).output == "公告"


async def test_plain_text_pdf_example_keeps_its_declared_format(monkeypatch):
    source = "%PDF-1.7 is an example header."
    _serve(monkeypatch, source, content_type="text/plain")
    assert (await _fetch()).output == source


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


def test_pdf_character_limit_counts_only_emitted_separators(monkeypatch):
    from core import document_parser
    from tests.support.pdf import pdf_bytes
    data = pdf_bytes(blank_cover=True)
    expected = document_parser.parse(data, "notice.pdf")
    length = expected["metadata"]["characters"]
    assert expected["metadata"]["locations"][-1]["end"] == length
    monkeypatch.setattr(document_parser, "MAX_CHARS", length)
    assert document_parser.parse(data, "notice.pdf") == expected
    monkeypatch.setattr(document_parser, "MAX_CHARS", length - 1)
    with pytest.raises(document_parser.DocumentError, match="document_text_limit"):
        document_parser.parse(data, "notice.pdf")


# ─── Compressed bodies ───
# The size limit applies to the decoded body before it exists. One 64 KiB
# network read of gzip can expand a thousandfold, and one of zstd (which httpx
# offers when zstandard is installed) to a gigabyte.

def _serve_encoded(monkeypatch, body: bytes, coding: str, sent: list | None = None):
    """``body`` as received, in the 64 KiB reads httpcore makes, with Content-Encoding ``coding``."""
    import httpx

    class Reads(httpx.AsyncByteStream):
        async def __aiter__(self):
            for start in range(0, len(body), 65536):
                yield body[start:start + 65536]

    def reply(request):
        if sent is not None:
            sent.append(request)
        return httpx.Response(200, headers={"Content-Type": "text/plain", "Content-Encoding": coding}, stream=Reads())
    _transport(monkeypatch, reply)


def _deflate(data: bytes, wbits: int) -> bytes:
    compressor = zlib.compressobj(9, zlib.DEFLATED, wbits)
    return compressor.compress(data) + compressor.flush()


_CODINGS = {"gzip": 31, "x-gzip": 31, "deflate": 15, "headerless deflate": -15}


@pytest.mark.parametrize("coding", list(_CODINGS))
async def test_a_compressed_page_is_decoded(monkeypatch, coding):
    text = "".join(f"line {i} of a compressed page\n" for i in range(1000))
    sent = []
    _serve_encoded(monkeypatch, _deflate(text.encode(), _CODINGS[coding]), coding.split()[-1], sent)
    result = await _fetch()
    assert not result.metadata.get("error"), result.output
    assert result.output.startswith("line 0 of") and "line 999 of a compressed page" in result.output
    assert sent[0].headers["Accept-Encoding"] == "gzip, deflate"


async def _peak_memory(call):
    """``call()``'s result and the most memory Python held during it, in bytes."""
    import tracemalloc
    tracemalloc.start()
    try:
        result = await call()
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("coding", ["gzip", "deflate"])
async def test_a_compression_bomb_is_refused_before_it_is_decoded(monkeypatch, coding):
    from tool.builtin import web_fetch
    bomb = _deflate(b"\0" * (128 << 20), _CODINGS[coding])  # 128 MiB in about 128 KB
    _serve_encoded(monkeypatch, bomb, coding)
    result, peak = await _peak_memory(_fetch)
    assert result.metadata["error"] is True and "byte limit" in result.output
    # The body and one decoded piece, each at most the limit (it held 64 MiB per read).
    assert peak < 3 * web_fetch.MAX_RESPONSE_SIZE, peak


@pytest.mark.parametrize("coding", ["zstd", "br", "gzip, gzip", "compress"])
async def test_a_coding_web_fetch_does_not_decode_is_refused_unread(monkeypatch, coding):
    import zstandard
    from tool.builtin import web_fetch
    compressor = zstandard.ZstdCompressor(level=3).compressobj()
    block = b"\0" * (16 << 20)
    bomb = b"".join([compressor.compress(block) for _ in range(8)] + [compressor.flush()])  # 128 MiB in one frame
    _serve_encoded(monkeypatch, bomb, coding)
    result, peak = await _peak_memory(_fetch)
    assert result.metadata["error_code"] == "unsupported_encoding" and coding in result.output
    assert result.metadata["http_status"] == 200
    assert peak < web_fetch.MAX_RESPONSE_SIZE, peak


# ─── Server-side request forgery ───
# web_fetch runs in the backend process, next to Redis, PostgreSQL, the desktop
# tunnels and the cloud metadata service. None of them may be read through it.

@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/admin", "http://10.0.0.5/internal", "http://192.168.1.1/",
    "http://100.100.100.200/latest/meta-data/", "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://[fd00::1]/", "http://0.0.0.0/",
    "http://localhost:6379/", "http://api.localhost/",
    # NAT64: 10.0.0.1 and the metadata service 100.100.100.200, and the local-use prefix.
    "http://[64:ff9b::a00:1]/", "http://[64:ff9b::6464:64c8]/", "http://[64:ff9b:1::808:808]/",
])
async def test_private_and_local_targets_are_refused_before_any_request(monkeypatch, url):
    import httpx
    sent = []
    _transport(monkeypatch, lambda request: sent.append(request) or httpx.Response(200, text="secret"))
    result = await web_fetch_tool.execute({"url": url}, ToolContext())
    assert result.metadata["error"] is True and result.metadata["error_code"] == "private_address"
    assert "secret" not in result.output and sent == []


@pytest.mark.parametrize("address, public", [
    ("64:ff9b::808:808", True), ("64:ff9b::a00:1", False), ("64:ff9b::6464:64c8", False),
    ("64:ff9b::7f00:1", False), ("64:ff9b:1::808:808", False), ("2606:4700::1111", True),
])
def test_a_nat64_address_is_judged_by_the_ipv4_address_it_carries(address, public):
    from core.public_address import is_public_address
    assert is_public_address(address) is public


async def test_a_name_that_resolves_to_a_private_address_is_refused(monkeypatch):
    import httpx
    import core.public_address as public_address

    async def resolve(host, port):
        return ["93.184.216.34", "10.20.30.40"] if host == "mixed.example.test" else ["10.20.30.40"]
    monkeypatch.setattr(public_address, "_resolve", resolve)
    sent = []
    _transport(monkeypatch, lambda request: sent.append(request) or httpx.Response(200, text="secret"))
    for url in ("https://intranet.example.test/", "https://mixed.example.test/"):
        result = await web_fetch_tool.execute({"url": url}, ToolContext())
        assert result.metadata["error_code"] == "private_address"
    assert sent == []


async def test_an_international_name_is_checked_under_the_name_it_is_requested_by(monkeypatch):
    """getaddrinfo encodes straße.de with IDNA 2003 as strasse.de, another domain; httpx sends xn--strae-oqa.de."""
    import httpx
    import core.public_address as public_address
    checked, sent = [], []

    async def resolve(host, port):
        checked.append(host)
        return ["93.184.216.34"]
    monkeypatch.setattr(public_address, "_resolve", resolve)
    _transport(monkeypatch, lambda request: sent.append(request.url.raw_host) or httpx.Response(200, text="page"))
    result = await web_fetch_tool.execute({"url": "https://straße.de/"}, ToolContext())
    assert result.output == "page"
    assert checked == ["xn--strae-oqa.de"] and sent == [b"xn--strae-oqa.de"]


@pytest.mark.parametrize("location", [
    "http://127.0.0.1:8000/admin", "http://100.100.100.200/latest/meta-data/", "http://localhost/",
])
async def test_a_redirect_to_a_private_address_is_not_followed(monkeypatch, location):
    import httpx
    sent = []

    def reply(request):
        sent.append(str(request.url))
        if request.url.host == "example.test":
            return httpx.Response(302, headers={"Location": location})
        return httpx.Response(200, text="secret")

    _transport(monkeypatch, reply)
    result = await _fetch()
    assert result.metadata["error_code"] == "private_address" and "secret" not in result.output
    assert sent == ["https://example.test/page"]


async def test_redirect_hops_are_bounded(monkeypatch):
    import httpx
    from tool.builtin import web_fetch
    sent = []

    def reply(request):
        sent.append(request)
        return httpx.Response(302, headers={"Location": f"/hop{len(sent)}"})

    _transport(monkeypatch, reply)
    result = await _fetch()
    assert result.metadata["error"] is True and "redirect" in result.output.lower()
    assert len(sent) == web_fetch.MAX_REDIRECTS + 1


# ─── DNS rebinding ───
# A name is resolved once and checked; the connection goes to the checked
# address. A second lookup (httpx's own, when it connects) could answer a
# private address the check never saw.

_PROXY_VARIABLES = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
                    "NO_PROXY", "no_proxy")


class _Recorder:
    """A local HTTP server that records each request target and Host header (and POST body) and answers with ``reply``."""

    def __init__(self, reply):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.requests = []
        self.bodies = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                recorder.bodies.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                self.do_GET()

            def do_GET(self):
                recorder.requests.append((self.path, self.headers.get("Host")))
                status, headers, body = reply(self.path)
                self.send_response(status)
                for name, value in {"Content-Type": "text/plain", **headers}.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def servers(monkeypatch):
    import urllib.request
    for name in _PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    # Only the environment configures a proxy: on macOS urllib, and httpx
    # through it, would add the system proxy.
    monkeypatch.setattr("httpx._utils.getproxies", urllib.request.getproxies_environment)
    started = []

    def start(reply):
        started.append(_Recorder(reply))
        return started[-1]
    yield start
    for server in started:
        server.close()


def _rebinding_dns(monkeypatch, names, public="93.184.216.34"):
    """One resolver for ``names``: the first answer for a name is public, every later one is 127.0.0.1.

    It answers both the check (core.public_address) and the system lookup a
    connection by name makes (anyio through socket.getaddrinfo).
    """
    import socket
    import core.public_address as public_address
    lookups = {}

    def answer(host):
        lookups[host] = lookups.get(host, 0) + 1
        return public if lookups[host] == 1 else "127.0.0.1"

    async def resolve(host, port):
        return [answer(host)] if host in names else [public]
    monkeypatch.setattr(public_address, "_resolve", resolve)
    system = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        return system(answer(name) if name in names else name, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return lookups


def _public_internet(monkeypatch, site, public_names, public="93.184.216.34"):
    """A connection to the public address, or by one of ``public_names``, reaches the local ``site`` server."""
    import anyio
    connect = anyio.connect_tcp

    async def connect_tcp(remote_host, remote_port, **kwargs):
        if remote_host == public or remote_host in public_names:
            return await connect("127.0.0.1", site.port, **kwargs)
        return await connect(remote_host, remote_port, **kwargs)
    monkeypatch.setattr(anyio, "connect_tcp", connect_tcp)


@pytest.mark.parametrize("hop", ["first request", "redirect"])
async def test_a_name_that_rebinds_to_a_private_address_reaches_only_the_checked_address(monkeypatch, servers, hop):
    internal = servers(lambda path: (200, {}, b"internal secret"))
    rebinding = f"http://rebind.example.test:{internal.port}/admin/delete?id=1"
    site = servers(lambda path: (302, {"Location": rebinding}, b"") if path == "/start"
                   else (200, {}, b"public page"))
    lookups = _rebinding_dns(monkeypatch, {"rebind.example.test"})
    _public_internet(monkeypatch, site, {"site.example.test"})

    url = rebinding if hop == "first request" else f"http://site.example.test:{internal.port}/start"
    result = await web_fetch_tool.execute({"url": url}, ToolContext())

    assert internal.requests == []
    assert "internal secret" not in result.output and "public page" in result.output
    # The checked address was connected to, under the URL's own name.
    assert site.requests[-1] == ("/admin/delete?id=1", f"rebind.example.test:{internal.port}")
    assert lookups == {"rebind.example.test": 1}


async def test_through_a_proxy_every_target_is_checked_before_it_is_sent(monkeypatch, servers):
    import core.public_address as public_address
    proxy = servers(lambda path: (200, {}, b"through the proxy"))
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy.port}")

    async def resolve(host, port):
        return ["10.20.30.40"] if host == "intranet.example.test" else ["93.184.216.34"]
    monkeypatch.setattr(public_address, "_resolve", resolve)

    result = await web_fetch_tool.execute({"url": "http://site.example.test/page"}, ToolContext())
    assert "through the proxy" in result.output
    assert proxy.requests == [("http://site.example.test/page", "site.example.test")]
    refused = await web_fetch_tool.execute({"url": "http://intranet.example.test/"}, ToolContext())
    assert refused.metadata["error_code"] == "private_address"
    assert len(proxy.requests) == 1


async def test_a_host_that_was_not_checked_is_never_connected_to():
    from core.public_address import PrivateAddressError
    from core.public_address import _VettedNetwork
    with pytest.raises(PrivateAddressError):
        await _VettedNetwork().connect_tcp("unchecked.example.test", 80)


async def test_the_connect_timeout_covers_every_address_of_a_host():
    """A name with eight addresses that never answer took the timeout eight times."""
    import asyncio
    import time
    import httpcore
    from core.public_address import _VettedNetwork

    class Network:
        def __init__(self):
            self.attempts = []

        async def connect_tcp(self, host, port, timeout=None, **kwargs):
            self.attempts.append((host, timeout))
            if host == "93.184.216.1":
                raise httpcore.ConnectError("refused")  # The next address is tried at once.
            await asyncio.sleep(timeout)
            raise httpcore.ConnectTimeout("no answer")

    network = _VettedNetwork()
    network._backend = Network()
    network.vetted["slow.example.test"] = [f"93.184.216.{i}" for i in range(1, 9)]
    started = time.monotonic()
    with pytest.raises(httpcore.ConnectTimeout):
        await network.connect_tcp("slow.example.test", 443, timeout=0.3)
    assert time.monotonic() - started < 0.5
    assert [host for host, _ in network._backend.attempts] == ["93.184.216.1", "93.184.216.2"]
    assert sum(timeout for _, timeout in network._backend.attempts) <= 0.6
