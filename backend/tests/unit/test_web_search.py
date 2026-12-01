"""Tests for built-in web search provider selection and Tavily requests."""

from types import SimpleNamespace

import httpx
import pytest

from tool.tool import ToolContext, ToolResult
from tool import web_search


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
    persisted = persisted_tool_metadata(result.metadata)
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
    receipt = persisted_tool_metadata(result.metadata)["tool_output_archive"]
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
