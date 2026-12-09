"""Web fetch tool: fetch and process web pages.

Matches opencode's webfetch.ts: supports text/markdown/html formats,
Cloudflare challenge retry, size limits, and proper HTML stripping.
"""
import codecs
import json
import re
import time
import zlib
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit

import httpcore
import httpx
from pydantic import BaseModel, Field

from core.document_parser import DocumentError, parse_isolated
from core.public_address import PrivateAddressError, require_public_url
from tool.framework.tool import ToolResult, ToolContext, define_tool
from tool.framework.truncation import MAX_BYTES, MAX_LINES, head_within
from tool.framework.permission_subjects import PermissionSubjects

MAX_RESPONSE_SIZE = 5 * 1024 * 1024  # 5MB
#: Redirects are followed one hop at a time so that every target is checked.
MAX_REDIRECTS = 10
#: The content codings web_fetch asks for and decodes itself. httpx would
#: decode a whole network read in one call, and with zstandard installed it
#: offers zstd, whose 32 KB can expand to a gigabyte before any size check.
ACCEPT_ENCODING = "gzip, deflate"
#: Ends a page that was cut. web_fetch shows the page's beginning, in one
#: piece, and stays within the generic tool-output limits with this marker,
#: so the generic head-and-tail cut never runs over a page (it kept a "tail"
#: from the middle of a long Chinese page, whose 50,000 characters were
#: about 141 KB).
CUT_MARKER = "\n\n... (content truncated: the first {kept} of {total} bytes are shown)"


def _bounded(content: str) -> tuple[str, bool]:
    """``content`` within MAX_LINES and MAX_BYTES, its marker included; whether it was cut."""
    total = len(content.encode("utf-8"))
    if total <= MAX_BYTES and content.count("\n") + 1 <= MAX_LINES:
        return content, False
    # The kept size never exceeds the total, so this is the most the marker takes.
    marker_bytes = len(CUT_MARKER.format(kept=total, total=total).encode("utf-8"))
    head = head_within(content, MAX_LINES - 2, MAX_BYTES - marker_bytes)
    return head + CUT_MARKER.format(kept=len(head.encode("utf-8")), total=total), True


class WebFetchArgs(BaseModel):
    url: str = Field(description="URL to fetch")
    format: str = Field(default="text", description="Output format: text, markdown, or html")
    timeout: int = Field(default=30, description="Timeout in seconds")


class _CharsetDeclaration(HTMLParser):
    """Read an HTML charset before decoding the document's text."""
    encoding = None

    def handle_starttag(self, tag, attrs):
        if tag != "meta" or self.encoding:
            return
        values = dict(attrs)
        label = values.get("charset")
        if not label and (values.get("http-equiv") or "").lower() == "content-type":
            match = re.search(r"""(?i)\bcharset\s*=\s*["']?([a-z0-9_.-]+)""", values.get("content") or "")
            label = match[1] if match else None
        if label:
            self.encoding = _text_encoding(label)


def _text_encoding(label):
    if label:
        try:
            # Reject codecs which cannot decode bytes to text.
            b"sample".decode(label.strip(), errors="replace")
            return codecs.lookup(label.strip()).name
        except (LookupError, ValueError, UnicodeError):
            pass
    return None


def _response_encoding(body, content_type, header_charset):
    for bom, encoding in ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
                          (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"),
                          (codecs.BOM_UTF8, "utf-8-sig")):
        if body.startswith(bom):
            return encoding
    if encoding := _text_encoding(header_charset):
        return encoding
    if content_type in {"text/html", "application/xhtml+xml"}:
        declaration = _CharsetDeclaration()
        declaration.feed(body[:1024].decode("latin-1"))
        if declaration.encoding:
            return declaration.encoding
    return "utf-8"


class _UnsupportedCoding(Exception):
    """The response body uses a content coding web_fetch does not decode."""


class _BodyDecoder:
    """Decodes a response body sent with Content-Encoding gzip, deflate or none, in bounded pieces."""

    def __init__(self, content_encoding: str):
        codings = [c for c in (part.strip().lower() for part in content_encoding.split(","))
                   if c not in ("", "identity")]
        if len(codings) > 1 or (codings and codings[0] not in ("gzip", "x-gzip", "deflate")):
            raise _UnsupportedCoding(content_encoding)
        self._headerless_deflate = codings == ["deflate"]
        # wbits | 32 reads a gzip or a zlib header; deflate should carry the zlib one.
        self._zlib = zlib.decompressobj(zlib.MAX_WBITS | 32) if codings else None

    def decode(self, data: bytes, limit: int) -> bytes:
        """``data`` decoded, at most ``limit`` (>= 1) bytes of it: a result of ``limit`` bytes may have more behind it."""
        if self._zlib is None:
            return data
        if self._headerless_deflate:
            self._headerless_deflate = False
            try:
                return self._zlib.decompress(data, limit)
            except zlib.error:
                # Some servers send deflate without the zlib header; httpx reads that too.
                self._zlib = zlib.decompressobj(-zlib.MAX_WBITS)
        return self._zlib.decompress(data, limit)


class _PageText(HTMLParser):
    """Extract static text and distinguish the document title from article content."""

    blocks = {"br", "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "td", "th",
              "blockquote", "pre", "hr"}

    def __init__(self, *, markdown: bool = False, base_url: str = ""):
        super().__init__(convert_charrefs=True)
        self.markdown = markdown
        self.base_url = base_url
        self.has_base = False
        self.in_table = False
        self.link = ""
        self.row_start = None
        self.cells = []
        self.header_row = False
        self.parts = []
        self.title = []
        self.in_head = self.in_title = self.in_raw_text = False
        self.has_script = self.has_body_text = False
        self.template_depth = 0

    def handle_starttag(self, tag, attrs):
        # Template contents belong to a separate document fragment until inserted.
        if tag == "template":
            self.template_depth += 1
        if self.template_depth:
            return
        if tag in {"head", "body"}:
            self.in_head = tag == "head"
        elif tag == "title":
            self.in_title = True
        elif tag in {"script", "style"}:
            self.in_raw_text = True
            self.has_script = self.has_script or tag == "script"
            return
        if not self.markdown:
            self.parts.append("\n" if tag in self.blocks else " ")
            return
        if tag == "base" and not self.has_base:
            target = self._target(attrs)
            if target:
                self.base_url = target
                self.has_base = True
        elif tag in {"p", "div", "br", "ul", "ol", "blockquote", "pre", "hr"}:
            self.parts.append("\n\n")
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag == "a":
            self.link = self._target(attrs)
            if self.link:
                self.parts.append("[")
        elif tag == "table":
            self.in_table = True
        elif tag == "tr":
            self.cells = []
            self.row_start = None
            self.header_row = False
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            self._end_cell()
            self.row_start = len(self.parts)
            self.header_row |= tag == "th"

    def _target(self, attrs):
        href = dict(attrs).get("href")
        try:
            target = urljoin(self.base_url, href) if href else ""
            return target if urlsplit(target).scheme in {"http", "https"} else ""
        except ValueError:
            return ""

    def _end_cell(self):
        if self.row_start is not None:
            cell = " ".join("".join(self.parts[self.row_start:]).split())
            self.cells.append(cell.replace("|", "\\|"))
            del self.parts[self.row_start:]
            self.row_start = None

    def handle_endtag(self, tag):
        if self.template_depth:
            if tag == "template":
                self.template_depth -= 1
            return
        if tag == "head":
            self.in_head = False
        elif tag == "title":
            self.in_title = False
        elif tag in {"script", "style"}:
            self.in_raw_text = False
            return
        if not self.markdown:
            self.parts.append(" ")
        elif tag == "a" and self.link:
            self.parts.append("](" + quote(self.link, safe=":/?#[]@!$&'*+,;=%~") + ")")
            self.link = ""
        elif tag in {"td", "th"}:
            self._end_cell()
        elif tag == "tr" and (self.cells or self.row_start is not None):
            self._end_cell()
            self.parts.append("| " + " | ".join(self.cells) + " |")
            if self.header_row:
                self.parts.append("\n| " + " | ".join(["---"] * len(self.cells)) + " |")
            self.cells = []
        elif tag == "table":
            self.in_table = False
            self.parts.append("\n\n")
        elif tag in {"title", "p", "div", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n\n")

    def handle_data(self, data):
        # HTMLParser decodes ordinary text once, while script/style data stays hidden.
        if self.template_depth or self.in_raw_text:
            return
        if self.markdown and self.in_table and self.row_start is None and not data.strip():
            return
        self.parts.append(data)
        if self.in_title:
            self.title.append(data)
        elif not self.in_head and data.strip():
            self.has_body_text = True

    def extract(self) -> tuple[str, bool]:
        title = " ".join("".join(self.title).split())
        if self.has_script and not self.has_body_text:
            return title, True
        text = "".join(self.parts).replace("\xa0", " ")
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n[ \t]+", "\n", text)
        return re.sub(r"\n{3,}", "\n\n", text).strip(), False


def _empty_body_hint(ctx: ToolContext) -> str:
    fallback = "Try another readable source for the article."
    if ctx.sandbox_error or not callable(getattr(ctx.sandbox, "desktop_lease", None)):
        return fallback
    visible = ctx.available_tools or frozenset()
    missing = [name for name in ("browser_action", "bash", "view_image") if name not in visible]
    frontier = ctx.exposure.discovery_ids
    if frontier is None and ctx.exposure.catalog is not None:
        frontier = ctx.exposure.catalog.entries
    if not missing:
        route = "Try browser_action."
    elif "capability_search" in visible and (frontier is None or all(name in frontier for name in missing)):
        route = f"Try capability_search(names={json.dumps(missing)}) to look for the remaining browser tools."
    elif {"skill_search", "skill", "bash"} <= visible:
        route = 'Try skill_search(name="dev-browser"). If found, load its instructions and use its browser operations.'
    else:
        return fallback
    return f"{route} If available, open the same URL and wait for visible article text. Otherwise try another readable source."


def _directory(url: str) -> tuple[str, str, str] | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    return parts.scheme, parts.netloc, parts.path.rpartition("/")[0]


def _static_history(ctx: ToolContext, url: str, format: str) -> tuple[bool, bool]:
    """A known empty representation, and evidence of other shells in its directory."""
    requested = url.partition("#")[0]
    directory = _directory(requested)
    view = ctx._history_view or ()
    start = next((i for i in reversed(range(len(view))) if view[i].role == "user"), None)
    if start is None:
        return False, False
    nearby = False
    for message in reversed(view[start + 1:]):
        if message.role != "assistant":
            continue
        for part in reversed(message.parts):
            # Assistant projections can carry dictionaries; ordinary sessions
            # retain typed parts, including the hidden canonical tool identity.
            get = part.get if isinstance(part, dict) else lambda key: getattr(part, key, None)
            if (get("type") != "tool" or get("status") not in {"completed", "error"}
                    or (get("canonical_tool_id") or get("tool")) != "web_fetch"):
                continue
            args = get("input") or {}
            meta = get("metadata") or {}
            if not isinstance(args, dict) or not isinstance(meta, dict) or args.get("format", "text") != format:
                continue
            sent = args.get("url")
            final = meta.get("final_url")
            identities = {u.partition("#")[0] for u in (sent, final) if isinstance(u, str)}
            empty = (get("status") == "completed" and meta.get("static_body_empty") is True
                     and meta.get("http_status") == 200)
            if requested in identities:
                # A synthetic reminder (no HTTP status) allows one fresh read if
                # the caller deliberately asks again. A later success wins too.
                return empty, nearby
            if empty and directory is not None and any(_directory(identity) == directory for identity in identities):
                nearby = True
    return False, nearby


def _env_proxy(url: str) -> str | None:
    """The environment proxy (HTTP(S)_PROXY, ALL_PROXY less NO_PROXY) that carries a request to ``url``."""
    import urllib.request

    parts = urlsplit(url)
    proxies = urllib.request.getproxies_environment()
    proxy = proxies.get(parts.scheme) or proxies.get("all")
    if not proxy or urllib.request.proxy_bypass_environment(parts.hostname or ""):
        return None
    return proxy


class _VettedNetwork(httpcore.AsyncNetworkBackend):
    """Connects a host only to the addresses ``_PublicTransport.vet`` checked for it.

    httpx would resolve the name again when it connects, and a DNS server can
    answer the check with a public address and the connection with a private
    one (DNS rebinding). The request keeps its URL, so the Host header, TLS SNI
    and certificate verification still use the name.
    """

    def __init__(self):
        self._backend = httpcore.AnyIOBackend()
        self.vetted: dict[str, list[str]] = {}

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        addresses = self.vetted.get(host)
        if not addresses:
            raise PrivateAddressError("The address of this host was not checked")
        # The connect timeout covers the host, not each of its addresses: a
        # name with many addresses that never answer would take it many times.
        deadline = None if timeout is None else time.monotonic() + timeout
        error = None
        for address in addresses:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                break
            try:
                return await self._backend.connect_tcp(address, port, timeout=remaining,
                                                       local_address=local_address, socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error or httpcore.ConnectTimeout("Timed out connecting to the host")

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise PrivateAddressError("web_fetch connects only to internet addresses")

    async def sleep(self, seconds):
        await self._backend.sleep(seconds)


class _PublicTransport(httpx.AsyncBaseTransport):
    """Sends a request to the vetted addresses of its host, or through the environment proxy."""

    def __init__(self):
        self._network = _VettedNetwork()
        ssl_context = httpx.create_ssl_context()
        self._direct = httpx.AsyncHTTPTransport(verify=ssl_context)
        # httpx takes no network backend; the httpcore pool it wraps does.
        self._direct._pool = httpcore.AsyncConnectionPool(ssl_context=ssl_context, network_backend=self._network)
        self._proxied: dict[str, httpx.AsyncHTTPTransport] = {}

    async def vet(self, url: str) -> None:
        """Check ``url`` before it is requested; a direct request connects only to the addresses checked here.

        Through a proxy the proxy resolves the name again, so a rebinding
        answer between the two lookups reaches whatever the proxy can reach. A
        deployment that sets a proxy relies on it to refuse private destinations.
        """
        addresses = await require_public_url(url)
        self._network.vetted[httpx.URL(url).raw_host.decode("ascii")] = addresses

    async def handle_async_request(self, request):
        proxy = _env_proxy(str(request.url))
        if proxy is None:
            return await self._direct.handle_async_request(request)
        if proxy not in self._proxied:
            self._proxied[proxy] = httpx.AsyncHTTPTransport(proxy=proxy)
        return await self._proxied[proxy].handle_async_request(request)

    async def aclose(self):
        for transport in (self._direct, *self._proxied.values()):
            await transport.aclose()


async def execute(args: WebFetchArgs, ctx: ToolContext) -> ToolResult:
    """Fetch a web page and extract content."""
    url = args.url
    if not url.startswith(("http://", "https://")):
        return ToolResult(
            title="Invalid URL",
            output="URL must start with http:// or https://",
            metadata={"error": True},
        )

    known_empty, nearby = _static_history(ctx, url, args.format) if args.format != "html" else (False, False)
    if known_empty:
        return ToolResult(
            title="Previous static read had no body",
            output=(f"No new HTTP request. The last static read of {url} in this turn had no body text. "
                    f"{_empty_body_hint(ctx)} Retry the static read if the source has changed."),
        )

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept-Encoding": ACCEPT_ENCODING,
    }
    if args.format == "markdown":
        headers["Accept"] = "text/markdown, text/html;q=0.9, */*;q=0.8"
    elif args.format == "html":
        headers["Accept"] = "text/html, */*;q=0.8"
    else:
        headers["Accept"] = "text/plain, text/html;q=0.9, */*;q=0.8"

    timeout = min(max(args.timeout, 5), 120)

    try:
        # The tool runs in the backend process, next to internal services and
        # the cloud metadata endpoint. The URL and every redirect target are
        # checked before they are requested, and connected to only as checked.
        transport = _PublicTransport()
        await transport.vet(url)
        async with httpx.AsyncClient(transport=transport, follow_redirects=False, timeout=timeout) as client:
            target, hops, challenged = url, 0, False
            while True:
                async with client.stream("GET", target, headers=headers) as resp:
                    if resp.next_request is not None:
                        if hops >= MAX_REDIRECTS:
                            raise httpx.TooManyRedirects("Exceeded maximum allowed redirects.", request=resp.request)
                        target = str(resp.next_request.url)
                        await transport.vet(target)
                        hops += 1
                        continue
                    if (not challenged and resp.status_code == 403
                            and resp.headers.get("cf-mitigated") == "challenge"):
                        headers["User-Agent"] = "openbox"
                        challenged = True
                        continue
                    resp.raise_for_status()
                    final_url = str(resp.url)
                    metadata = {"http_status": resp.status_code, "final_url": final_url}
                    length = resp.headers.get("content-length", "")
                    size_error = ToolResult(title="Response too large",
                                            output=f"Response exceeds {MAX_RESPONSE_SIZE} byte limit",
                                            metadata={**metadata, "error": True})
                    if length.isascii() and length.isdecimal() and int(length) > MAX_RESPONSE_SIZE:
                        return size_error
                    try:
                        decoder = _BodyDecoder(resp.headers.get("content-encoding", ""))
                    except _UnsupportedCoding as exc:
                        return ToolResult(
                            title="Unsupported content encoding",
                            output=(f"The server sent this page with Content-Encoding: {exc}, which web_fetch "
                                    f"does not decode (it asks for {ACCEPT_ENCODING})."),
                            metadata={**metadata, "error": True, "error_code": "unsupported_encoding"})
                    # Both the bytes received and the bytes decoded stay within the limit;
                    # a decoded piece one byte over it ends the read before more is decoded.
                    received, body = 0, bytearray()
                    async for chunk in resp.aiter_raw():
                        received += len(chunk)
                        if received > MAX_RESPONSE_SIZE:
                            return size_error
                        decoded = decoder.decode(chunk, MAX_RESPONSE_SIZE - len(body) + 1)
                        if len(body) + len(decoded) > MAX_RESPONSE_SIZE:
                            return size_error
                        body.extend(decoded)
                    content_type = resp.headers.get("content-type", "").partition(";")[0].strip().lower()
                    redirected = hops > 0
                    break

        if content_type in {"application/pdf", "application/x-pdf"} or (
            content_type in {"", "application/octet-stream", "binary/octet-stream"} and body.startswith(b"%PDF-")
        ):
            if args.format == "html":
                return ToolResult(title="PDF source", output="This URL returns a PDF. Request text or markdown to read it.",
                                  metadata={**metadata, "error": True, "error_code": "unsupported_representation"})
            try:
                document = await parse_isolated(bytes(body), "source.pdf", allow_partial_pdf=True)
            except (DocumentError, TimeoutError) as exc:
                reason = str(exc) if isinstance(exc, DocumentError) else "document_parse_limit"
                message = {
                    "document_ocr_required": "This PDF contains a scanned page that requires OCR.",
                    "document_no_text": "This PDF has no extractable text. Image-only pages require OCR.",
                    "document_password_protected": "This PDF is password protected.",
                    "document_parse_failed": "The PDF could not be parsed. It may be damaged or incomplete.",
                }.get(reason, f"Could not extract the PDF within the parser limits ({reason}).")
                return ToolResult(title="PDF text unavailable", output=message,
                                  metadata={**metadata, "error": True, "error_code": reason})
            content = "".join(section["body"] for section in document["sections"])
            if pages := document["metadata"].get("ocr_required_pages"):
                metadata["ocr_required_pages"] = pages
                skipped = ", ".join(map(str, pages))
                content = f"Partial PDF text. Pages requiring OCR were omitted: {skipped}.\n\n{content}"
        else:
            encoding = _response_encoding(body, content_type, resp.charset_encoding)
            if (content_type.startswith(("image/", "audio/", "video/")) or content_type in {"application/zip", "application/gzip"}
                    or (b"\x00" in body[:1024] and not encoding.lower().startswith(("utf-16", "utf-32")))):
                return ToolResult(title="Binary source", output="This URL returned a binary file without a supported text representation.",
                                  metadata={**metadata, "error": True, "error_code": "unsupported_binary"})
            content = body.decode(encoding, errors="replace")

            if content_type in {"text/html", "application/xhtml+xml"} and args.format != "html":
                page = _PageText(markdown=args.format == "markdown", base_url=final_url)
                page.feed(content)
                page.close()
                content, empty_body = page.extract()
                if empty_body:
                    metadata["static_body_empty"] = True
                    if not nearby and final_url != url:
                        same_page, same_directory = _static_history(ctx, final_url, args.format)
                        nearby = same_page or same_directory
                    related = (" Static reads here have repeatedly returned empty shells this turn;"
                               " use another route before trying more URL variants.") if nearby else ""
                    content += f"\n\nThis static HTML response contains no body text.{related} {_empty_body_hint(ctx)}"

        title = f"Fetched {final_url} (HTTP {resp.status_code})"
        if redirected and args.format != "html":
            content = f"{title}\n\n{content}"

        # Truncate to reasonable size
        from agent.recording import retain_full_output
        retain_full_output(ctx, content)
        content, cut = _bounded(content)

        if cut:
            metadata["truncated"] = True
        return ToolResult(title=title, output=content, metadata=metadata)
    except PrivateAddressError as e:
        return ToolResult(
            title="Address not allowed",
            output=f"web_fetch cannot read {url}: {e}. Only public internet addresses can be fetched.",
            metadata={"error": True, "error_code": "private_address"},
        )
    except httpx.HTTPStatusError as e:
        return ToolResult(
            title=f"HTTP {e.response.status_code}",
            output=f"HTTP error {e.response.status_code} fetching {e.response.url}",
            metadata={"http_status": e.response.status_code, "final_url": str(e.response.url), "error": True},
        )
    except Exception as e:
        return ToolResult(
            title=f"Error fetching {url}",
            output=str(e),
            metadata={"error": True},
        )


WEB_FETCH_DESCRIPTION = """\
Fetches content from a specified URL and returns it in the requested format.

- Takes a URL and optional format (text, markdown, html) as input
- Fetches the URL content and converts to requested format (text by default)
- Returns the content in the specified format
- Use this tool when you need to retrieve and analyze web content

Usage notes:
  - The URL must be a fully-formed valid URL
  - Format options: "text" (default), "markdown", or "html"
  - This tool is read-only and does not modify any files
  - Results may be truncated if the content is very large (>50KB)
  - Redirects are followed; use the final URL when citing the page."""

web_fetch_tool = define_tool(
    "web_fetch",
    description=WEB_FETCH_DESCRIPTION,
    parameters=WebFetchArgs,
    execute=execute,
    sandbox_required=False,
    parallel_safe=True,
    permission_subjects=PermissionSubjects(targets=lambda args, workdir: [args.get("url", "")]),
    persisted_metadata=frozenset({"http_status", "final_url", "static_body_empty"}),
)
