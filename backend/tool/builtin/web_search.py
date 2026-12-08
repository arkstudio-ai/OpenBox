"""Web search tool: search the web using DuckDuckGo or configurable endpoint."""
import asyncio
import json
import os
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qs, urlsplit

from pydantic import BaseModel, Field, StringConstraints

from tool.framework.tool import ToolResult, ToolContext, define_tool
from tool.framework.truncation import save_full_output
from core.log import create_logger

log = create_logger("tool.web_search")


# Each result is a discovery excerpt. A single long indexed page must not
# replace later titles/URLs, or be mistaken for a verified primary source.
SNIPPET_CHARS = 480
ANSWER_CHARS = 960
MAX_STEP_SOURCES = 20
GROUP_RESULT_CHARS = 4_800
GROUP_SNIPPET_CHARS = 180
_Query = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


@dataclass
class _SearchPage:
    query: str
    provider: str
    rows: list[dict]
    answer: str = ""
    notice: str = ""


@dataclass
class _StepSources:
    # URL -> (query, title, excerpt), for short citations between sibling calls.
    shown: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    pending: int = 0
    returned: int = 0
    capacity: asyncio.Condition = field(default_factory=asyncio.Condition)


def _source(row: dict) -> tuple[str, str, str]:
    title = row.get("title") or row.get("name") or ""
    url = row.get("url") or row.get("link") or ""
    snippet = row.get("content") or row.get("snippet") or row.get("description") or ""
    return str(title), url.strip() if isinstance(url, str) else "", str(snippet)


def _search_payload(response) -> dict:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _distinct_sources(rows: list) -> list[dict]:
    sources = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        for value in (row.get("url"), row.get("link")):
            if not isinstance(value, str):
                continue
            url = value.strip()
            if not url or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
                continue
            try:
                parsed = urlsplit(url)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.port == 0:
                    continue
            except ValueError:
                continue
            sources.setdefault(url, {**row, "url": url})
            break
    return list(sources.values())


def _result_rows(data: dict, *keys: str) -> list[dict] | None:
    """An empty list is a valid search; a missing or unusable result list is not."""
    if data.get("error"):
        return None
    rows = next((data[key] for key in keys if key in data), None)
    if not isinstance(rows, list):
        return None
    usable = _distinct_sources(rows)
    return usable if usable or not rows else None


def _excerpt(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _search_result(query: str, provider: str, rows: list[dict], *, total: int,
                   answer: str = "") -> ToolResult:
    lines = [f"Search results for: {query}\n"]
    metadata = {"provider": provider, "query": query, "results": []}
    clipped = bool(answer and len(answer) > ANSWER_CHARS)
    if answer:
        lines.append(f"Answer: {_excerpt(answer, ANSWER_CHARS)}\n")
    for index, row in enumerate(rows, 1):
        title, url, snippet = _source(row)
        metadata["results"].append({"title": title, "url": url, "snippet": snippet})
        lines.append(f"{index}. {title}")
        if url:
            lines.append(f"   URL: {url}")
        if snippet:
            text = str(snippet)
            lines.append(f"   {_excerpt(text, SNIPPET_CHARS)}")
            clipped |= len(text) > SNIPPET_CHARS
        if provider == "tavily" and isinstance(row.get("score"), (int, float)) and row["score"]:
            lines.append(f"   Score: {row['score']:.2f}")
        lines.append("")

    if clipped:
        # Standard seven-day operator archive. Tool-part history retains the
        # opaque receipt; raw provider text and host paths never enter the model prompt.
        receipt = save_full_output(json.dumps(
            {**metadata, "answer": answer}, ensure_ascii=False,
        ))
        metadata["truncated"] = True
        if receipt:
            metadata["tool_output_archive"] = Path(receipt).name
        lines.append("Search excerpts shortened; open the listed source URLs to verify their contents.")
    return ToolResult(title=f"Search: {query} ({total} results)", output="\n".join(lines), metadata=metadata)


class WebSearchArgs(BaseModel):
    query: _Query | Annotated[list[_Query], Field(min_length=1, max_length=6)] = Field(
        description="One query, or up to six related queries searched together with a shared source limit."
    )
    max_results: int = Field(default=5, description="Maximum distinct sources across the queries (1 to 20)")
    search_depth: str = Field(
        default="basic",
        description="Search depth: 'basic' (balanced), 'advanced' (highest relevance, 2x cost), 'fast' (lower latency), 'ultra-fast' (minimum latency). Only used with Tavily provider.",
    )
    topic: str = Field(
        default="general",
        description="Search topic: 'general', 'news' (real-time events), or 'finance'. Only used with Tavily provider.",
    )
    time_range: str | None = Field(
        default=None,
        description="Filter results by recency: 'day', 'week', 'month', or 'year'. Only used with Tavily provider.",
    )
    include_answer: bool = Field(
        default=False,
        description="Include an LLM-generated answer summarizing results. Only used with Tavily provider.",
    )


def _merge_pages(queries: list[str], pages: list[_SearchPage | ToolResult], state: _StepSources, maximum: int) -> ToolResult:
    if len(pages) == 1 and isinstance(pages[0], ToolResult):
        return pages[0]
    # No awaits between dividing the step quota and claiming the displayed URLs.
    remaining = max(0, MAX_STEP_SOURCES - state.returned)
    quota = min(maximum, (remaining + state.pending - 1) // state.pending)
    if len(pages) == 1:
        page = pages[0]
        rows = [row for row in page.rows if isinstance(row, dict)]
        urls = [url for row in rows if (url := _source(row)[1])]
        distinct = set(urls)
        if len(page.rows) <= quota and len(distinct) == len(page.rows) and distinct.isdisjoint(state.shown):
            # Preserve the original single-query receipt, including provider metadata.
            for row in rows:
                title, url, snippet = _source(row)
                if url:
                    state.shown[url] = (page.query, title, _excerpt(snippet, SNIPPET_CHARS))
            state.returned += len(rows)
            result = _search_result(page.query, page.provider, rows, total=len(rows), answer=page.answer)
            if page.notice:
                result.output = page.notice + "\n" + result.output
            return result

    raw = []
    sections = []
    clipped = False
    for query, page in zip(queries, pages):
        heading = f"Search results for: {_excerpt(query, 120)}"
        clipped |= len(query) > 120
        if isinstance(page, ToolResult):
            sections.append([heading, _excerpt(page.output, 200)])
            raw.append({"query": query, "status": page.output})
            clipped |= len(page.output) > 200
            continue
        section = [heading]
        if page.notice:
            section.append(page.notice)
        if page.answer:
            section.append("Answer: " + _excerpt(page.answer, 180))
            clipped |= len(page.answer) > 180
        sections.append(section)
        raw.append({"query": query, "provider": page.provider, "results": page.rows, "answer": page.answer})
        if page.notice:
            raw[-1]["notice"] = page.notice

    # Reserve all headings, answers and the notice before distributing space
    # in rank order across queries. A URL is either visible in full or remains
    # unclaimed, so another search can return it.
    notice = "Some matches or excerpts were shortened or omitted. Open source URLs to verify."
    headings_size = sum(len(line) + 1 for lines in sections for line in lines) + len(sections)
    budget = GROUP_RESULT_CHARS - headings_size - len(notice) - 2
    counts = [0] * len(pages)
    matched = set()
    ranks = max((len(page.rows) for page in pages if isinstance(page, _SearchPage)), default=0)
    for rank in range(ranks):
        for i, page in enumerate(pages):
            if isinstance(page, ToolResult) or rank >= len(page.rows) or not isinstance(page.rows[rank], dict):
                continue
            title, url, snippet = _source(page.rows[rank])
            if not url:
                clipped = True
                continue
            excerpt = _excerpt(snippet, GROUP_SNIPPET_CHARS)
            if url in state.shown:
                clipped = True
                if i in matched:
                    continue
                owner, source, original = state.shown[url]
                entry = f'Matched "{_excerpt(source, 60)}" from "{_excerpt(owner, 60)}".'
                if snippet and not original.startswith(excerpt.rstrip("…")):
                    entry += " " + _excerpt(snippet, 90)
                if len(entry) + 1 <= budget:
                    matched.add(i)
                    sections[i].append(entry)
                    budget -= len(entry) + 1
                continue
            entry = f"{counts[i] + 1}. {_excerpt(title, 100)}\n   URL: {url}"
            if excerpt:
                entry += f"\n   {excerpt}"
            if quota <= 0 or len(entry) + 1 > budget:
                clipped = True
                continue
            clipped |= len(title) > 100 or excerpt != snippet or bool(page.rows[rank].get("score"))
            sections[i].append(entry)
            budget -= len(entry) + 1
            quota -= 1
            counts[i] += 1
            state.returned += 1
            state.shown[url] = (page.query, title, excerpt)

    output = "\n\n".join("\n".join(lines) for lines in sections)
    metadata = {}
    if clipped:
        metadata["truncated"] = True
        output += "\n\n" + notice
        receipt = save_full_output(json.dumps(raw, ensure_ascii=False))
        if receipt:
            metadata["tool_output_archive"] = Path(receipt).name
    if all(isinstance(page, ToolResult) and page.metadata.get("error") for page in pages):
        metadata["error"] = True
    return ToolResult(title="Search: " + ", ".join(_excerpt(query, 80) for query in queries), output=output, metadata=metadata)


async def execute(args: WebSearchArgs, ctx: ToolContext) -> ToolResult:
    queries = [args.query] if isinstance(args.query, str) else list(dict.fromkeys(args.query))
    maximum = max(1, min(args.max_results, MAX_STEP_SOURCES))
    state = ctx.step_state("web_search.sources", _StepSources) if ctx.message_id else _StepSources()
    async with state.capacity:
        # Leave a place for each in-flight sibling. A failed or cancelled call releases it.
        await state.capacity.wait_for(lambda: state.returned >= MAX_STEP_SOURCES
                                      or state.returned + state.pending < MAX_STEP_SOURCES)
        if state.returned >= MAX_STEP_SOURCES:
            return ToolResult(title="Search source limit reached",
                              output=f"This step has already shown {MAX_STEP_SOURCES} sources. Open the listed URLs to verify their contents.",
                              metadata={"source_limit_reached": True})
        maximum = min(maximum, MAX_STEP_SOURCES - state.returned)
        state.pending += 1
    try:
        async def fetch(query):
            try:
                return await _search_one(args.model_copy(update={"query": query, "max_results": maximum}))
            except Exception as exc:
                log.warning("Web search failed: %s", exc)
                return ToolResult(title=f"Search: {query}", output=f"Search failed: {exc}", metadata={"error": True})

        pages = await asyncio.gather(*(fetch(query) for query in queries))
        return _merge_pages(queries, pages, state, maximum)
    finally:
        async with state.capacity:
            state.pending -= 1
            state.capacity.notify_all()


def _unsupported_options(args: WebSearchArgs, provider: str, reason: str = "") -> ToolResult | None:
    options = [f"{key}={_excerpt(str(value), 40)}" for key, value in args.model_dump(exclude_defaults=True).items()
               if key in {"topic", "time_range", "search_depth", "include_answer"}]
    if not options:
        return None
    message = f"{provider} cannot apply {', '.join(options)}. No unfiltered search was sent."
    return ToolResult(title="Search options unavailable", output=" ".join(filter(None, (reason, message))),
                      metadata={"error": True, "provider": provider, "error_code": "unsupported_search_options"})


async def _search_one(args: WebSearchArgs) -> _SearchPage | ToolResult:
    from core.config import get_config

    config = get_config().provider.get("search")
    options = (config.options or {}) if config else {}
    endpoint = options.get("endpoint", "")
    key = (config.api_key if config else None) or options.get("api_key") or ""
    if (options.get("type", "").lower() == "tavily" or key.startswith("tvly-")
            or urlsplit(endpoint).hostname in {"api.tavily.com", "tavily.com"}):
        key = key or os.environ.get("TAVILY_API_KEY", "")
        if not key:
            return ToolResult(title="Search unavailable", output="Tavily requires an API key.",
                              metadata={"provider": "tavily", "error": True, "error_code": "authentication"})
        return await _search_tavily(args, key)
    if endpoint:
        return (_unsupported_options(args, "custom")
                or await _search_custom(args.query, args.max_results, endpoint, key))
    if key := os.environ.get("TAVILY_API_KEY"):
        return await _search_tavily(args, key)
    return (_unsupported_options(args, "duckduckgo")
            or await _search_duckduckgo(args.query, args.max_results))


async def _search_tavily(args: WebSearchArgs, api_key: str) -> _SearchPage | ToolResult:
    """Search using Tavily API (POST https://api.tavily.com/search)."""
    import httpx

    try:
        body: dict = {
            "query": args.query,
            "max_results": min(args.max_results, 20),
            "search_depth": args.search_depth,
            "topic": args.topic,
            "include_answer": args.include_answer,
            "include_raw_content": False,
            "include_images": False,
        }
        if args.time_range:
            body["time_range"] = args.time_range

        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                "https://api.tavily.com/search",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                },
                json=body,
            )
            resp.raise_for_status()
            data = _search_payload(resp)

        results = _result_rows(data, "results")
        if results is None:
            return ToolResult(title="Tavily search failed", output="Tavily returned an invalid result list.",
                              metadata={"provider": "tavily", "error": True, "error_code": "invalid_response"})
        answer = data.get("answer")
        if not isinstance(answer, str):
            answer = ""
        if not results and not answer:
            return ToolResult(title=f"Search: {args.query}", output=f"No results found for: {args.query}",
                              metadata={"provider": "tavily"})
        return _SearchPage(args.query, "tavily", results[:args.max_results], answer)

    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status not in (408, 429) and status < 500:
            code = "authentication" if status in (401, 403) else "request_rejected"
            return ToolResult(title="Tavily search failed", output=f"Tavily {code.replace('_', ' ')} error (HTTP {status}).",
                              metadata={"provider": "tavily", "error": True, "http_status": status, "error_code": code})
        reason = "Tavily rate limit reached (HTTP 429)." if status == 429 else f"Tavily returned HTTP {status}."
    except httpx.RequestError:
        status = None
        reason = "Tavily could not be reached."

    unsupported = _unsupported_options(args, "duckduckgo", reason)
    if unsupported:
        unsupported.metadata["provider"] = "tavily"
        if status is not None:
            unsupported.metadata["http_status"] = status
        return unsupported
    notice = reason + " Using DuckDuckGo general web search."
    result = await _search_duckduckgo(args.query, args.max_results)
    if isinstance(result, _SearchPage):
        result.notice = notice
    else:
        result.output = notice + "\n" + result.output
        result.metadata["provider"] = "duckduckgo"
    return result


async def _search_duckduckgo(query: str, max_results: int) -> _SearchPage | ToolResult:
    """Search using DuckDuckGo HTML endpoint."""
    try:
        import httpx

        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            # Use DuckDuckGo Lite (HTML version)
            resp = await client.get(
                "https://lite.duckduckgo.com/lite/",
                params={"q": query},
                headers={"User-Agent": "OpenAgent/1.0"},
            )
            resp.raise_for_status()

            results = None if resp.status_code == 202 else _parse_ddg_html(resp.text, max_results)
            if results is None:
                return ToolResult(
                    title="Web search unavailable",
                    output="The search provider returned an unreadable page or requires verification. Use another available source.",
                    metadata={"provider": "duckduckgo", "error": True},
                )
            if not results:
                return ToolResult(
                    title=f"Search: {query}",
                    output=f"No results found for: {query}",
                )

            return _SearchPage(query, "duckduckgo", results)

    except ImportError:
        return ToolResult(
            title=f"Search: {query}",
            output="The backend HTTP client for web search is unavailable.",
            metadata={"error": True},
        )
    except Exception as e:
        log.warning(f"DuckDuckGo search failed: {e}")
        return ToolResult(
            title=f"Search: {query}",
            output=f"Search failed: {e}", metadata={"error": True},
        )


async def _search_custom(query: str, max_results: int, endpoint: str, api_key: str | None) -> _SearchPage | ToolResult:
    """Query a configurable JSON search endpoint using its q parameter."""
    try:
        import httpx

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                endpoint,
                params={"q": query, "format": "json", "count": max_results},
                headers=headers,
            )
            resp.raise_for_status()
            data = _search_payload(resp)

            # Try common response formats
            results = _result_rows(data, "results", "organic", "items")
            if results is None:
                return ToolResult(title="Search unavailable", output="The search endpoint returned an invalid result list.",
                                  metadata={"provider": "custom", "error": True, "error_code": "invalid_response"})

            return _SearchPage(query, "custom", results[:max_results])

    except Exception as e:
        log.warning(f"Custom search failed: {e}")
        return ToolResult(
            title=f"Search: {query}",
            output=f"Search failed: {e}", metadata={"error": True},
        )


class _LiteResults(HTMLParser):
    """Read result anchors and their following snippet cells from DuckDuckGo Lite."""

    def __init__(self):
        super().__init__()
        self.results = []
        self.fallback = []
        self.challenge = False
        self.no_matches = False
        self.current = None
        self.field = ""
        self.text = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form" and attrs.get("id") == "challenge-form":
            self.challenge = True
        classes = (attrs.get("class") or "").split()
        if "no-results" in classes or "result--no-result" in classes:
            self.no_matches = True
        if tag == "a" and ("result-link" in classes or "nofollow" in (attrs.get("rel") or "").split()):
            href = attrs.get("href") or ""
            try:
                parsed = urlsplit(href)
                if parsed.path == "/l/" and parsed.hostname in (None, "duckduckgo.com", "lite.duckduckgo.com"):
                    href = next(iter(parse_qs(parsed.query).get("uddg", [])), "")
                if urlsplit(href).scheme not in ("http", "https"):
                    return
            except ValueError:
                return
            self.current = {"title": "", "url": href, "snippet": ""}
            target = self.results if "result-link" in classes else self.fallback
            target.append(self.current)
            self.field = "title"
            self.text = []
        elif tag == "td" and "result-snippet" in classes and self.current is not None:
            self.field = "snippet"
            self.text = []

    def handle_data(self, data):
        if not self.field and data.strip().lower().startswith(("no results found", "no more results")):
            self.no_matches = True
        if self.field:
            self.text.append(data)

    def handle_endtag(self, tag):
        if (tag, self.field) in (("a", "title"), ("td", "snippet")):
            self.current[self.field] = " ".join("".join(self.text).split())
            self.field = ""


def _parse_ddg_html(html: str, max_results: int) -> list[dict] | None:
    parser = _LiteResults()
    parser.feed(html)
    parser.close()
    if parser.challenge:
        return None
    if parser.no_matches and not parser.results:
        return []
    rows = _distinct_sources([row for row in (parser.results or parser.fallback) if row["title"]])
    return rows[:max(0, max_results)] if rows else None


web_search_tool = define_tool(
    "web_search",
    description="""\
Search the web for information. Returns search results with titles, URLs, and snippets.

Usage tips:
- Use search_depth="basic" (default) for everyday queries. Use "advanced" for complex research needing high relevance (costs 2x).
- Set topic="news" for real-time events (politics, sports, breaking news). Use "finance" for market/financial data.
- Set time_range="day" or "week" to find only recent results.
- Set include_answer=true when you need a quick summarized answer in addition to source links.
- For simple factual lookups, include_answer=true with max_results=3 is usually sufficient.
- For deep research, use search_depth="advanced" with max_results=10 and review the full results.""",
    parameters=WebSearchArgs,
    execute=execute,
    sandbox_required=False,
    parallel_safe=True,
    persisted_metadata=frozenset({"tool_output_archive", "http_status", "count"}),
)
