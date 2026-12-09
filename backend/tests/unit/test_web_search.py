"""Tests for built-in web search provider selection and Tavily requests."""

from types import SimpleNamespace

import httpx
import pytest

from tool.framework.tool import ToolContext, ToolResult
from tool.builtin import web_search


@pytest.fixture(autouse=True)
def _operator_archive(tmp_path, monkeypatch):
    from tool.framework import truncation
    monkeypatch.setattr(truncation, "_data_dir", str(tmp_path))


@pytest.mark.asyncio
async def test_execute_uses_tavily_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-key")

    import core.config

    monkeypatch.setattr(core.config, "get_config", lambda: SimpleNamespace(provider={}))

    async def fake_tavily(args: web_search.WebSearchArgs, api_key: str) -> ToolResult:
        assert args.query == "OpenBox"
        assert api_key == "tvly-test-key"
        return ToolResult(title="Search: OpenBox", output="ok", metadata={"provider": "tavily"})

    async def fail_duckduckgo(query: str, max_results: int) -> ToolResult:
        pytest.fail(f"unexpected DuckDuckGo fallback for {query!r} ({max_results})")

    monkeypatch.setattr(web_search, "_search_tavily", fake_tavily)
    monkeypatch.setattr(web_search, "_search_duckduckgo", fail_duckduckgo)

    result = await web_search.execute(web_search.WebSearchArgs(query="OpenBox"), ToolContext())

    assert result.metadata["provider"] == "tavily"


@pytest.mark.asyncio
async def test_tavily_request_and_result_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "answer": "OpenBox is an AI Agent execution platform.",
                "results": [
                    {
                        "title": "OpenBox",
                        "url": "https://example.com/openbox",
                        "content": "An isolated Agent runtime.",
                        "score": 0.99,
                    }
                ],
            }

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            captured["client_kwargs"] = kwargs

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def post(self, url: str, **kwargs: object) -> FakeResponse:
            captured["url"] = url
            captured.update(kwargs)
            return FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    args = web_search.WebSearchArgs(
        query="OpenBox",
        max_results=3,
        search_depth="advanced",
        topic="general",
        time_range="week",
        include_answer=True,
    )
    page = await web_search._search_tavily(args, "tvly-test-key")
    result = web_search._merge_pages(["OpenBox"], [page], web_search._StepSources(pending=1), 3)

    assert captured["url"] == "https://api.tavily.com/search"
    assert captured["headers"] == {
        "Content-Type": "application/json",
        "Authorization": "Bearer tvly-test-key",
    }
    assert captured["json"] == {
        "query": "OpenBox",
        "max_results": 3,
        "search_depth": "advanced",
        "topic": "general",
        "include_answer": True,
        "include_raw_content": False,
        "include_images": False,
        "time_range": "week",
    }
    assert result.metadata["provider"] == "tavily"
    assert result.metadata["results"][0]["url"] == "https://example.com/openbox"


def test_duckduckgo_lite_results_parse_attributes_redirect_and_following_snippet():
    markup = """
    <a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fa%3Fx%3D1%26y%3D2&amp;rut=id" class='result-link'>A &amp; <b>B</b></a>
    <a class="result-link" href="https://example.org/c">C</a>
    <td class='result-snippet'>Current <b>official</b> notice.</td>
    """
    assert web_search._parse_ddg_html(markup, 2) == [
        {"title": "A & B", "url": "https://example.org/a?x=1&y=2", "snippet": ""},
        {"title": "C", "url": "https://example.org/c", "snippet": "Current official notice."},
    ]
    assert len(web_search._parse_ddg_html(markup, 1)) == 1
    assert web_search._parse_ddg_html('<a href="https://example.org/old" rel="nofollow">Old</a>', 5)[0]["title"] == "Old"


async def test_duckduckgo_verification_is_reported_as_unavailable(monkeypatch):
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _request: httpx.Response(202, text='<form id="challenge-form"></form>'))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    result = await web_search._search_duckduckgo("public release date", 5)
    assert result.metadata == {"provider": "duckduckgo", "error": True}
    assert "No results" not in result.output


@pytest.mark.parametrize("provider", ["tavily", "custom", "duckduckgo"])
async def test_long_provider_snippets_keep_every_citation_and_a_complete_operator_receipt(provider, monkeypatch, tmp_path):
    import json
    from tool.framework import truncation

    monkeypatch.setattr(truncation, "_data_dir", str(tmp_path))
    urls = ["https://source.example/甲?section=1&variant=A", "https://source.example/乙?section=2"]
    titles = ["食品行业规范·修订公告", "监管部门依据"]
    short = "short excerpt，原样保留。"
    long = "食品📘条例第一条。\n" * 300 + "ARCHIVED_TAIL"
    snippets = [long, short]
    markup = "".join(
        f'<a class="result-link" href="{url}">{title}</a><td class="result-snippet">{snippet}</td>'
        for url, title, snippet in zip(urls, titles, snippets)
    )
    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, *args, **kwargs):
            results = [dict(title=title, url=url, content=snippet, score=0.9)
                       for title, url, snippet in zip(titles, urls, snippets)]
            return httpx.Response(200, request=httpx.Request("POST", "https://search.example/"),
                                  json={"results": results})

        async def get(self, *args, **kwargs):
            request = httpx.Request("GET", "https://search.example/")
            if provider == "duckduckgo":
                return httpx.Response(200, request=request, text=markup)
            rows = [dict(name=title, link=url, description=snippet)
                    for title, url, snippet in zip(titles, urls, snippets)]
            return httpx.Response(200, request=request, json={"organic": rows})

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    if provider == "tavily":
        result = await web_search._search_tavily(web_search.WebSearchArgs(query="food"), "test")
    elif provider == "custom":
        result = await web_search._search_custom("food", 2, "https://search.example/", None)
    else:
        result = await web_search._search_duckduckgo("food", 2)
    result = web_search._merge_pages(["food"], [result], web_search._StepSources(pending=1), 2)
    assert result.output.index("1. " + titles[0]) < result.output.index("2. " + titles[1])
    assert all(url in result.output for url in urls)
    assert short in result.output and "ARCHIVED_TAIL" not in result.output
    assert "…" in result.output and str(tmp_path) not in result.output and "�" not in result.output
    assert result.metadata["provider"] == provider
    assert result.metadata["results"][0]["snippet"].endswith("ARCHIVED_TAIL")
    archive, = tmp_path.iterdir()
    from agent.tools.result_metadata import persisted_tool_metadata
    persisted = persisted_tool_metadata(result.metadata, web_search.web_search_tool)
    assert archive.name not in result.output
    assert persisted == {"truncated": True, "tool_output_archive": archive.name}
    source = json.loads(archive.read_text())
    assert source["provider"] == provider and "ARCHIVED_TAIL" in str(source["results"])


def test_short_result_is_byte_identical_and_does_not_create_an_archive(tmp_path, monkeypatch):
    from tool.framework import truncation
    monkeypatch.setattr(truncation, "_data_dir", str(tmp_path))
    result = web_search._search_result("q", "tavily", [
        {"title": "first", "url": "https://one.example/", "content": "keep this\nline", "score": 0.7},
        {"title": "second", "url": "https://two.example/"},
    ], total=2, answer="short answer")
    assert result.output == ("Search results for: q\n\nAnswer: short answer\n\n1. first\n"
                             "   URL: https://one.example/\n   keep this\nline\n   Score: 0.70\n\n"
                             "2. second\n   URL: https://two.example/\n")
    assert not list(tmp_path.iterdir())

def test_missing_archive_does_not_misrepresent_source_availability(monkeypatch):
    monkeypatch.setattr(web_search, "save_full_output", lambda _text: None)
    url = "https://primary.example/rule?q=original#section"
    raw = "界📘" * 1000 + "answer tail"
    result = web_search._search_result("q", "tavily", [{"url": url, "title": "Rule"}], total=1, answer=raw)
    assert url in result.output and "answer tail" not in result.output
    assert "open the listed source URLs" in result.output
    assert result.metadata["truncated"] is True
    assert "tool_output_archive" not in result.metadata


async def test_multiple_queries_interleave_and_keep_source_attribution_when_one_fails(monkeypatch):
    calls = []
    async def search(args):
        calls.append(args.query)
        if args.query == "offline":
            raise RuntimeError("provider unavailable")
        return web_search._SearchPage(args.query, "custom", [
            {"title": "Shared", "url": "https://test/shared", "snippet": args.query + " evidence"},
            {"title": args.query, "url": "https://test/" + args.query},
        ])

    monkeypatch.setattr(web_search, "_search_one", search, raising=False)
    result = await web_search.web_search_tool.execute({"query": ["a", "b", "offline", "a"], "max_results": 3}, ToolContext())
    assert calls == ["a", "b", "offline"]
    assert result.output.count("https://test/shared") == 1
    assert all(word in result.output for word in ("https://test/a", "https://test/b", "b evidence", "provider unavailable"))
    assert not result.metadata.get("error")


async def test_independent_sibling_searches_share_only_the_current_steps_sources(monkeypatch):
    import asyncio
    import copy
    async def search(args):
        await asyncio.sleep(0)
        return web_search._SearchPage(args.query, "custom", [
            {"title": "Same source", "url": "https://shared.test/", "snippet": args.query + " evidence"},
            *[{"title": f"{args.query}{i}", "url": f"https://{args.query}.test/{i}"} for i in range(12)],
        ])
    monkeypatch.setattr(web_search, "_search_one", search, raising=False)
    ctx = ToolContext(session_id="s1", message_id="m1")
    async def run(q, context):
        return (await web_search.web_search_tool.execute({"query": q, "max_results": 12}, context)).output
    outputs = await asyncio.gather(run("alpha", copy.copy(ctx)), run("beta", copy.copy(ctx)))
    assert sum(x.count("https://shared.test/") for x in outputs) == 1
    assert sum(x.count("   URL: ") for x in outputs) == web_search.MAX_STEP_SOURCES
    for query, output in zip(["alpha", "beta"], outputs):
        assert query + " evidence" in output and query + ".test/" in output
    ctx.message_id = "m2"
    assert "https://shared.test/" in await run("alpha", ctx)
    assert "https://shared.test/" in await run("alpha", ToolContext(session_id="different", message_id="m1"))


async def test_grouped_search_bounds_total_and_archives_every_provider_row(monkeypatch, tmp_path):
    import json
    from agent.tools.result_metadata import persisted_tool_metadata

    queries = ["query" + str(i) for i in range(6)]
    long_url = "https://example.test/long?" + "x" * 5_000
    pages = {}
    for q in queries:
        rows = [
            {"title": "Very long URL", "url": long_url},
            *[{"title": f"Official {q} source {i}", "url": f"https://{q}.test/{i}",
               "content": (q + "证据") * 100 + "whole source", "score": 0.6} for i in range(18)],
        ]
        pages[q] = web_search._SearchPage(q, "tavily", rows, answer=q * 60)

    async def search(args):
        return pages[args.query]

    monkeypatch.setattr(web_search, "_search_one", search)
    ctx = ToolContext(message_id="step")
    result = await web_search.web_search_tool.execute({"query": queries, "max_results": 20}, ctx)
    assert len(result.output) <= web_search.GROUP_RESULT_CHARS
    assert all(f"https://{q}.test/0" in result.output for q in queries)
    assert long_url[:120] not in result.output and "whole source" not in result.output
    state = ctx.step_state("web_search.sources", web_search._StepSources)
    assert set(state.shown) == {line.removeprefix("   URL: ") for line in result.output.splitlines() if line.startswith("   URL: ")}
    assert len(state.shown) == state.returned < 20
    receipt = persisted_tool_metadata(result.metadata, web_search.web_search_tool)["tool_output_archive"]
    archived = json.loads((tmp_path / receipt).read_text())
    assert archived == [dict(query=p.query, provider=p.provider, results=p.rows, answer=p.answer) for p in pages.values()]


def test_grouped_errors_are_bounded_and_only_all_failed_marks_the_call():
    queries = ["q" * 1_000, "r" * 1_000]
    errors = [ToolResult(title="error", output="provider unavailable " * 80, metadata={"error": True})] * 2

    def merge(pages):
        return web_search._merge_pages(queries, pages, web_search._StepSources(pending=1), 5)

    failed = merge(errors)
    assert failed.metadata["error"] and len(failed.output) < web_search.GROUP_RESULT_CHARS
    no_matches = ToolResult(title="No matches", output="No results found")
    partial = merge([errors[0], no_matches])
    assert not partial.metadata.get("error") and "No results found" in partial.output


async def test_missing_http_client_marks_provider_unavailable(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "httpx", None)
    result = await web_search._search_duckduckgo("research", 3)
    assert result.metadata["error"] and "unavailable" in result.output


@pytest.mark.parametrize("status,options,expected_calls,notice", [
    (401, {}, 1, "authentication"),
    (422, {"time_range": "week"}, 1, "HTTP 422"),
    (429, {"topic": "news", "time_range": "week"}, 1, "time_range=week"),
    (503, {"include_answer": True}, 1, "include_answer=True"),
    (429, {}, 2, "rate limit"),
    (503, {}, 2, "HTTP 503"),
])
async def test_tavily_failure_preserves_requested_options(monkeypatch, status, options, expected_calls, notice):
    import core.config

    hosts = []
    def respond(request):
        hosts.append(request.url.host)
        if request.url.host == "api.tavily.com":
            return httpx.Response(status)
        return httpx.Response(200, text='<a class="result-link" href="https://example.test/notice">Result</a>')

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(core.config, "get_config", lambda: SimpleNamespace(provider={}))
    monkeypatch.setenv("TAVILY_API_KEY", "test")
    result = await web_search.web_search_tool.execute({"query": "notices", **options}, ToolContext())
    assert notice in result.output and len(hosts) == expected_calls
    if expected_calls == 1:
        assert result.metadata["error"] and "https://example.test/notice" not in result.output
    else:
        assert result.metadata["provider"] == "duckduckgo"
        assert "DuckDuckGo" in result.output and "https://example.test/notice" in result.output


@pytest.mark.parametrize("endpoint", [None, "https://search.example.test/"])
async def test_configured_non_tavily_route_rejects_filters_before_network(monkeypatch, endpoint):
    import core.config
    providers = {"search": SimpleNamespace(options={"endpoint": endpoint}, api_key=None)} if endpoint else {}
    monkeypatch.setattr(core.config, "get_config", lambda: SimpleNamespace(provider=providers))
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: pytest.fail("unfiltered query sent"))
    result = await web_search.web_search_tool.execute({"query": "notice", "time_range": "week"}, ToolContext())
    assert result.metadata["error_code"] == "unsupported_search_options" and "time_range=week" in result.output


@pytest.mark.parametrize("form", ['<form id="challenge-form">', "<FORM id='challenge-form'>"])
async def test_challenge_links_never_become_search_results(monkeypatch, form):
    client = httpx.AsyncClient
    markup = form + '<a rel="nofollow" href="https://example.test/help">Help</a></form>'
    mock = httpx.MockTransport(lambda r: httpx.Response(200, text=markup))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=mock, **kw))
    result = await web_search._search_duckduckgo("notice", 5)
    assert result.metadata["error"] and "example.test/help" not in result.output


@pytest.mark.parametrize("provider", ["tavily", "custom"])
@pytest.mark.parametrize("body", ['{"error":"unavailable"}', "<html>Service unavailable</html>"])
async def test_invalid_search_payload_is_distinct_from_zero_matches(monkeypatch, provider, body):
    client = httpx.AsyncClient
    mock = httpx.MockTransport(lambda _: httpx.Response(200, text=body))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=mock, **kw))
    if provider == "tavily":
        result = await web_search._search_tavily(web_search.WebSearchArgs(query="q"), "key")
    else:
        result = await web_search._search_custom("q", 1, "https://search.test/", None)
    assert result.metadata["error_code"] == "invalid_response"
    assert result.metadata["provider"] == provider


async def test_non_text_tavily_answer_preserves_source_links(monkeypatch):
    import core.config

    monkeypatch.setattr(core.config, "get_config", lambda: SimpleNamespace(provider={}))
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test")
    url = "https://source.test/rule"
    reply = {"answer": {"detail": "malformed optional answer"}, "results": [{"title": "Rule", "url": url}]}
    client = httpx.AsyncClient
    mock = httpx.MockTransport(lambda _: httpx.Response(200, json=reply))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=mock, **kw))
    result = await web_search.web_search_tool.execute({"query": "notice", "include_answer": True}, ToolContext())
    assert url in result.output and "malformed optional answer" not in result.output
    assert result.metadata["results"][0]["url"] == url


async def test_no_upstream_request_after_step_limit_and_new_step_starts_fresh(monkeypatch):
    calls = []
    async def search(args):
        calls.append(args.query)
        return web_search._SearchPage(args.query, "mock", [{"url": f"https://test/{i}"} for i in range(args.max_results)])
    monkeypatch.setattr(web_search, "_search_one", search)
    ctx = ToolContext(message_id="first")
    await web_search.web_search_tool.execute({"query": "initial", "max_results": 20}, ctx)
    blocked = await web_search.web_search_tool.execute({"query": ["a", "b", "c", "d", "e", "f"]}, ctx)
    assert calls == ["initial"] and blocked.metadata["source_limit_reached"]
    ctx.message_id = "second"
    await web_search.web_search_tool.execute({"query": "next"}, ctx)
    assert calls == ["initial", "next"]


@pytest.mark.parametrize("outcome", ["success", "empty", "cancelled"])
async def test_last_source_slot_with_two_inflight_searches(monkeypatch, outcome):
    import asyncio
    import copy
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def search(args):
        calls.append(args.query)
        if args.query == "first":
            entered.set()
            await release.wait()
            if outcome == "empty":
                return web_search._SearchPage("first", "mock", [])
        return web_search._SearchPage(args.query, "mock", [{"url": "https://test/" + args.query}])
    monkeypatch.setattr(web_search, "_search_one", search)
    ctx = ToolContext(message_id="step")
    state = ctx.step_state("web_search.sources", web_search._StepSources)
    state.returned = web_search.MAX_STEP_SOURCES - 1
    async def run(q):
        return await web_search.execute(web_search.WebSearchArgs(query=q), copy.copy(ctx))
    first = asyncio.create_task(run("first"))
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(run("second"))
    await asyncio.sleep(0)
    assert calls == ["first"]
    if outcome == "cancelled":
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    else:
        release.set()
        await first
    result = await asyncio.wait_for(second, 2)
    assert state.pending == 0 and state.returned == web_search.MAX_STEP_SOURCES
    assert calls == (["first"] if outcome == "success" else ["first", "second"])
    assert bool(result.metadata.get("source_limit_reached")) == (outcome == "success")


async def test_mixed_results_charge_only_rows_with_a_source_url(monkeypatch):
    async def mixed(args):
        return web_search._SearchPage(args.query, "mock", [
            {"title": "Placeholder", "url": " "}, {"title": "Rule", "url": "https://source.test/rule"},
        ])
    monkeypatch.setattr(web_search, "_search_one", mixed)
    ctx = ToolContext(message_id="step")
    result = await web_search.web_search_tool.execute({"query": "notice", "max_results": 1}, ctx)
    assert "https://source.test/rule" in result.output and "Placeholder" not in result.output
    assert ctx.step_state("web_search.sources", web_search._StepSources).returned == 1


async def test_grouped_transient_fallback_is_disclosed_for_each_query(monkeypatch):
    import core.config
    def respond(req):
        if req.url.host == "api.tavily.com":
            raise httpx.ReadTimeout("upstream timed out", request=req)
        link = "https://source.test/" + req.url.params["q"]
        return httpx.Response(200, text=f'<a class="result-link" href="{link}">Result</a>')
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(core.config, "get_config", lambda: SimpleNamespace(provider={}))
    monkeypatch.setenv("TAVILY_API_KEY", "test")
    report = await web_search.web_search_tool.execute({"query": ["one", "two"]}, ToolContext())
    assert report.output.count("Using DuckDuckGo") == 2
    assert "https://source.test/one" in report.output and "https://source.test/two" in report.output


@pytest.mark.parametrize("provider", ["custom", "tavily"])
async def test_provider_filters_unusable_rows_before_limiting_sources(monkeypatch, provider):
    import core.config

    options = {"endpoint": "https://custom.test/search"} if provider == "custom" else {"type": "tavily"}
    search = SimpleNamespace(options=options, api_key="example")
    monkeypatch.setattr(core.config, "get_config", lambda: SimpleNamespace(provider={"search": search}))
    url = "https://source.test/valid"
    rows = [None, {"title": "Missing link", "url": "  "}, {"title": "Valid", "url": url}]
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"results": rows}))
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    result = await web_search.web_search_tool.execute({"query": "notice", "max_results": 1}, ToolContext())
    assert [item["url"] for item in result.metadata["results"]] == [url]
    assert url in result.output and "Missing link" not in result.output


@pytest.mark.parametrize("provider", ["custom", "tavily", "duckduckgo"])
async def test_unusable_and_duplicate_urls_leave_room_for_distinct_sources(monkeypatch, provider):
    import core.config

    options = {"endpoint": "https://custom.test/search"} if provider == "custom" else {"type": provider}
    config = {} if provider == "duckduckgo" else {"search": SimpleNamespace(options=options, api_key="example")}
    monkeypatch.setattr(core.config, "get_config", lambda: SimpleNamespace(provider=config))
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    first, second = "https://source.test/first", "https://source.test/second"
    urls = ["unavailable", "https://source.test:oops/post", "https://bad host.test/page", first, first, second]
    if provider == "duckduckgo":
        response = httpx.Response(200, text="".join(f'<a class="result-link" href="{url}">Title</a>' for url in urls))
    else:
        rows = [{"url": url, "title": "Title"} for url in urls[:-1]]
        response = httpx.Response(200, json={"results": [*rows, {"url": "unknown", "link": second}]})
    client = httpx.AsyncClient
    mock = httpx.MockTransport(lambda _: response)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=mock, **kw))
    result = await web_search.web_search_tool.execute({"query": "notice", "max_results": 2}, ToolContext())
    assert first in result.output and second in result.output and "URL: unavailable" not in result.output


@pytest.mark.parametrize("markup,empty", [
    ("<html>Temporarily unavailable</html>", False),
    ('<a class="result-link" href="https://source.test:oops/page">Notice</a>', False),
    ('<div class="no-results"><h1>No results found for this query</h1></div>', True),
])
async def test_ddg_zero_matches_requires_a_recognized_empty_page(monkeypatch, markup, empty):
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=markup))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    result = await web_search._search_duckduckgo("notice", 4)
    assert bool(result.metadata.get("error")) is not empty
    assert ("No results found" in result.output) is empty
