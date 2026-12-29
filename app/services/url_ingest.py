"""Fetch an official public website page for the existing document upload pipeline."""
from __future__ import annotations

import ipaddress
import concurrent.futures
import os
import re
import socket
import ssl
import time
import unicodedata
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser
from typing import Any

import httpcore
import httpx

from services import uploads

USER_AGENT = "RPG-NeuralMesh-Ingest/1.0"
MAX_REDIRECTS = 5
_BLOCKED_HOSTS = {"example.com", "example.org", "example.net"}
_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost", ".test", ".invalid")
_STRIPPED_TAGS = {"script", "style", "noscript", "svg", "nav", "header", "footer", "aside"}
_BLOCK_TAGS = {"p", "blockquote", "pre", "ul", "ol", "table", *(f"h{i}" for i in range(1, 7))}
# elements whose text never runs into the text beside it
_SPACED_TAGS = _BLOCK_TAGS | {"br", "div", "li", "tr", "td", "th", "section", "article", "main", "dt", "dd", "figure", "figcaption", "caption"}
# a start tag that ends an open one of its kind, and the element the search for it does not leave
_IMPLIED_ENDS = {
    "li": ({"li"}, {"ul", "ol"}),
    "p": ({"p"}, {"div", "li", "td", "th", "table", "section", "article", "blockquote"}),
    "tr": ({"tr"}, {"table"}),
    "td": ({"td", "th"}, {"tr", "table"}),
    "th": ({"td", "th"}, {"tr", "table"}),
}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_GATE_MARKERS = ("cf-turnstile", "g-recaptcha", "hcaptcha")
_LOGIN_MARKERS = ("sign in to continue", "log in to continue", "login required", "subscribe to continue")
_MAX_TAG_DEPTH = 200
_FETCH_SECONDS = 60.0
_TOO_SLOW = "The website could not be read within 60 seconds."
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _ssl_verify() -> ssl.SSLContext | str:
    ca_file = os.getenv("SSL_CERT_FILE") or os.getenv("REQUESTS_CA_BUNDLE")
    if ca_file:
        return ca_file
    context = ssl.create_default_context()
    if hasattr(ssl, "enum_certificates"):
        context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    return context


class _Element:
    def __init__(self, tag: str, attrs: list[tuple[str, str | None]] | None = None):
        self.tag = tag
        self.attrs = dict(attrs or [])
        self.children: list[_Element | str] = []


class _TreeParser(HTMLParser):
    _VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Element("root")
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _IMPLIED_ENDS:
            ends, within = _IMPLIED_ENDS[tag]
            for index in range(len(self.stack) - 1, 0, -1):
                if self.stack[index].tag in within:
                    break
                if self.stack[index].tag in ends:
                    del self.stack[index:]
                    break
        if len(self.stack) >= _MAX_TAG_DEPTH:
            raise uploads.UploadRefused("The webpage is nested too deeply to be read.")
        element = _Element(tag, attrs)
        self.stack[-1].children.append(element)
        if tag not in self._VOID_TAGS:
            self.stack.append(element)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.stack[-1].children.append(_Element(tag, attrs))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)


def _plain(element: _Element, omitted: frozenset[str] = frozenset()) -> str:
    if element.tag in _STRIPPED_TAGS or element.tag == "title" or element.tag in omitted:
        return ""
    text = "".join(child if isinstance(child, str) else _plain(child, omitted) for child in element.children)
    return f" {text} " if element.tag in _SPACED_TAGS else text


def _normalized_text(element: _Element, omitted: frozenset[str] = frozenset()) -> str:
    return " ".join(_plain(element, omitted).split())


def _table_rows(element: _Element) -> list[str]:
    rows: list[str] = []

    def visit(node: _Element) -> None:
        for child in node.children:
            if not isinstance(child, _Element) or child.tag in _STRIPPED_TAGS:
                continue
            if child.tag == "table":
                continue
            if child.tag == "tr":
                cells = [
                    _normalized_text(cell)
                    for cell in child.children
                    if isinstance(cell, _Element) and cell.tag in {"th", "td"}
                ]
                cells = [cell for cell in cells if cell]
                if cells:
                    rows.append("| " + " | ".join(cells) + " |")
            else:
                visit(child)

    visit(element)
    if len(rows) > 1:
        return [rows[0], "| " + " | ".join("---" for _ in rows[0].strip("| ").split(" | ")) + " |", *rows[1:]]
    return rows


def _list_lines(element: _Element) -> list[str]:
    lines: list[str] = []
    for child in element.children:
        if not isinstance(child, _Element) or child.tag in _STRIPPED_TAGS:
            continue
        if child.tag == "li":
            text = _normalized_text(child, frozenset({"ul", "ol"}))
            if text:
                lines.append(f"- {text}")
            for nested in child.children:
                if isinstance(nested, _Element) and nested.tag in {"ul", "ol"}:
                    lines.extend(_list_lines(nested))
        elif child.tag in {"ul", "ol"}:
            lines.extend(_list_lines(child))
        else:
            lines.extend(_list_lines(child))
    return lines


def _contains_block(element: _Element) -> bool:
    return any(
        isinstance(child, _Element)
        and (child.tag in _BLOCK_TAGS or _contains_block(child))
        for child in element.children
        if isinstance(child, _Element) and child.tag not in _STRIPPED_TAGS
    )


def _markdown_blocks(root: _Element) -> list[str]:
    blocks: list[str] = []

    def visit(element: _Element) -> None:
        if element.tag in _STRIPPED_TAGS or element.tag == "title":
            return
        pending: list[str] = []

        def flush() -> None:
            text = " ".join("".join(pending).split())
            if text:
                blocks.append(text)
            pending.clear()

        for child in element.children:
            if isinstance(child, str):
                pending.append(child)
                continue
            if child.tag in _STRIPPED_TAGS or child.tag == "title":
                continue
            if child.tag in _BLOCK_TAGS:
                flush()
                if child.tag.startswith("h") and child.tag[1:].isdigit():
                    text = _normalized_text(child)
                    if text:
                        blocks.append(f"{'#' * int(child.tag[1:])} {text}")
                elif child.tag in {"ul", "ol"}:
                    lines = _list_lines(child)
                    if lines:
                        blocks.append("\n".join(lines))
                elif child.tag == "table":
                    rows = _table_rows(child)
                    if rows:
                        blocks.append("\n".join(rows))
                elif child.tag == "blockquote":
                    visit(child)
                else:
                    text = _normalized_text(child)
                    if text:
                        blocks.append(text)
            elif _contains_block(child):
                flush()
                visit(child)
            else:
                pending.append(_plain(child))
        flush()

    visit(root)
    return blocks


def _slug(value: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    return (slug[:80].rstrip("-") or "website")


def extract_url_markdown(url: str, html_or_text: str, plain_text: bool = False) -> tuple[str, str]:
    """Return Markdown and a safe ``.md`` filename for a fetched HTML or text page."""
    try:
        if plain_text:
            parsed = urlsplit(url)
            fallback = unquote(parsed.path.rsplit("/", 1)[-1]).rsplit(".", 1)[0] or parsed.hostname or "website"
            return html_or_text, f"{_slug(fallback)}.md"
        parser = _TreeParser()
        parser.feed(html_or_text)
        parser.close()

        def find_title(node: _Element) -> str:
            if node.tag == "title":
                return " ".join(
                    "".join(child if isinstance(child, str) else _plain(child) for child in node.children).split()
                )
            for child in node.children:
                if isinstance(child, _Element) and child.tag not in _STRIPPED_TAGS:
                    found = find_title(child)
                    if found:
                        return found
            return ""

        title = find_title(parser.root)
        blocks = _markdown_blocks(parser.root)
        if title:
            blocks.insert(0, f"# {title}")
        markdown = "\n\n".join(blocks).strip()

        parsed = urlsplit(url)
        fallback = unquote(parsed.path.rsplit("/", 1)[-1]).rsplit(".", 1)[0] or parsed.hostname or "website"
        return markdown, f"{_slug(title or fallback)}.md"
    except RecursionError as exc:
        raise uploads.UploadRefused("The webpage is nested too deeply to be read.") from exc


def _domain_name(host: str) -> str:
    if not host.isascii():
        raise uploads.UploadRefused("International domain names are not accepted. Use a plain ASCII domain.")
    try:
        normalized = host.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise uploads.UploadRefused("Enter a valid public website domain.") from exc
    try:
        ipaddress.ip_address(normalized)
    except ValueError:
        pass
    else:
        raise uploads.UploadRefused("Use a public website domain, not an IP address.")
    labels = normalized.split(".")
    label_pattern = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
    if (
        len(normalized) > 253
        or len(labels) < 2
        or any(not label_pattern.fullmatch(label) for label in labels)
        or not re.search(r"[a-z]", labels[-1])
    ):
        raise uploads.UploadRefused("Enter a valid public website domain.")
    if normalized in _BLOCKED_HOSTS or normalized.endswith(_BLOCKED_SUFFIXES) or any(
        normalized.endswith(f".{blocked}") for blocked in _BLOCKED_HOSTS
    ):
        raise uploads.UploadRefused("Local and placeholder website domains are not allowed.")
    return normalized


def _resolve_dns(hostname: str, port: int, deadline: float | None = None) -> list[tuple[Any, ...]]:
    if deadline is None:
        return socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise uploads.UploadRefused(_TOO_SLOW)
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = executor.submit(socket.getaddrinfo, hostname, port, type=socket.SOCK_STREAM)
    try:
        return future.result(timeout=remaining)
    except concurrent.futures.TimeoutError as exc:
        raise uploads.UploadRefused(_TOO_SLOW) from exc
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def _validate_and_resolve(url: str, deadline: float | None = None) -> tuple[str, str, tuple[str, ...]]:
    if not isinstance(url, str) or not url.strip() or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise uploads.UploadRefused("Enter a valid HTTPS website URL.")
    try:
        parsed = urlsplit(url.strip())
        port = parsed.port
        host = parsed.hostname
    except ValueError as exc:
        raise uploads.UploadRefused("Enter a valid HTTPS website URL.") from exc
    if parsed.scheme.lower() != "https" or not parsed.netloc or not host:
        raise uploads.UploadRefused("Only public HTTPS website URLs can be read.")
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise uploads.UploadRefused("Website URLs with embedded credentials are not allowed.")
    if port is not None and not 1 <= port <= 65535:
        raise uploads.UploadRefused("Enter a valid HTTPS website URL.")

    hostname = _domain_name(host)
    allowlist = os.getenv("NEURALMESH_ALLOWED_URL_DOMAINS", "").strip()
    if allowlist:
        allowed = []
        for entry in allowlist.split(","):
            try:
                allowed.append(_domain_name(entry.strip()))
            except uploads.UploadRefused:
                continue
        if not any(hostname == domain or hostname.endswith(f".{domain}") for domain in allowed):
            raise uploads.UploadRefused("This website domain is not on the configured allowlist.")

    try:
        records = _resolve_dns(hostname, port or 443, deadline)
    except (OSError, socket.gaierror) as exc:
        raise uploads.UploadRefused("The website domain could not be resolved.") from exc
    addresses: list[str] = []
    for record in records:
        try:
            address = ipaddress.ip_address(record[4][0].split("%", 1)[0])
        except ValueError as exc:
            raise uploads.UploadRefused("The website domain resolved to an invalid address.") from exc
        if isinstance(address, ipaddress.IPv6Address) and address in _NAT64:  # an IPv4 address behind a translator
            address = ipaddress.ip_address(address.packed[-4:])
        if not address.is_global or address.is_multicast:
            raise uploads.UploadRefused("The website domain resolves to a non-public address.")
        if str(address) not in addresses:
            addresses.append(str(address))
    if not addresses:
        raise uploads.UploadRefused("The website domain did not resolve to a public address.")

    netloc = hostname + (f":{port}" if port and port != 443 else "")
    normalized = urlunsplit(("https", netloc, parsed.path or "/", parsed.query, ""))
    return normalized, hostname, tuple(addresses)


def validate_official_url(url: str) -> str:
    """Validate HTTPS, domain policy, allowlisting and every DNS answer; return its normalized URL."""
    return _validate_and_resolve(url)[0]


class _DeadlineStream(httpcore.NetworkStream):
    """A connection that waits no longer than the whole fetch may still take, so a site that sends its headers byte by
    byte is left at the deadline too."""

    def __init__(self, stream: httpcore.NetworkStream, deadline: float):
        self.stream = stream
        self.deadline = deadline

    def _left(self, timeout: float | None) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise httpcore.ReadTimeout(_TOO_SLOW)
        return left if timeout is None else min(timeout, left)

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self.stream.read(max_bytes, self._left(timeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.stream.write(buffer, self._left(timeout))

    def close(self) -> None:
        self.stream.close()

    def start_tls(self, ssl_context: ssl.SSLContext, server_hostname: str | None = None, timeout: float | None = None) -> httpcore.NetworkStream:
        return _DeadlineStream(self.stream.start_tls(ssl_context, server_hostname, self._left(timeout)), self.deadline)

    def get_extra_info(self, info: str) -> Any:
        return self.stream.get_extra_info(info)


class _PinnedBackend(httpcore.SyncBackend):
    def __init__(self, hostname: str, addresses: tuple[str, ...], deadline: float | None = None):
        self.deadline = deadline
        self.hostname = hostname
        self.addresses = addresses
        self.backend = httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        if host.casefold() != self.hostname:
            raise httpcore.ConnectError("The HTTP client requested an unvalidated host.")
        last_error: Exception | None = None
        for address in self.addresses:
            try:
                stream = self.backend.connect_tcp(address, port, timeout, local_address, socket_options)
                return stream if self.deadline is None else _DeadlineStream(stream, self.deadline)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        if last_error:
            raise last_error
        raise httpcore.ConnectError("The website has no validated public addresses.")


def _make_client(hostname: str, addresses: tuple[str, ...], deadline: float | None = None) -> httpx.Client:
    verify = _ssl_verify()
    transport = httpx.HTTPTransport(verify=verify, trust_env=False, retries=0)
    # HTTPX has no public DNS-pinning hook; replace the backend before the first request.
    transport._pool._network_backend = _PinnedBackend(hostname, addresses, deadline)
    return httpx.Client(
        transport=transport,
        follow_redirects=False,
        timeout=20.0,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
        verify=verify,
        trust_env=False,
    )


def _read_response(response: httpx.Response, deadline: float | None = None) -> bytes:
    declared = response.headers.get("content-length")
    if declared:
        try:
            if int(declared) > uploads.MAX_BYTES:
                raise uploads.UploadRefused("The webpage is larger than the upload size limit.")
        except ValueError:
            pass
    content = bytearray()
    for chunk in response.iter_raw():
        if deadline is not None and time.monotonic() >= deadline:
            raise uploads.UploadRefused(_TOO_SLOW)
        content.extend(chunk)
        if len(content) > uploads.MAX_BYTES:
            raise uploads.UploadRefused("The webpage is larger than the upload size limit.")
    return bytes(content)


def _fetch_once(url: str, deadline: float | None = None, allow_robots_4xx: bool = False) -> tuple[int, dict[str, str], bytes, str]:
    normalized, hostname, addresses = _validate_and_resolve(url, deadline)
    try:
        remaining = deadline - time.monotonic() if deadline is not None else 20.0
        if remaining <= 0:
            raise uploads.UploadRefused(_TOO_SLOW)
        with _make_client(hostname, addresses, deadline) as client:
            client.timeout = httpx.Timeout(remaining)
            with client.stream("GET", normalized) as response:
                status_code = response.status_code
                headers = dict(response.headers)
                if status_code in _REDIRECT_STATUSES:
                    return status_code, headers, b"", normalized
                if status_code in {401, 403, 429}:
                    raise uploads.UploadRefused("This website blocked automated reading or requires sign-in.")
                if status_code == 404 or (allow_robots_4xx and 400 <= status_code < 500):
                    return status_code, headers, b"", normalized
                if status_code != 200:
                    raise uploads.UploadRefused("The website could not be read.")
                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if response.headers.get("content-encoding", "identity").strip().lower() not in {"", "identity"}:
                    raise uploads.UploadRefused("The website sends this page compressed although it was asked not to, so it is not read. "
                                                "Save the page as a file and upload that.")
                if content_type not in {"text/html", "text/plain"}:
                    raise uploads.UploadRefused("Only HTML and plain-text webpages can be read.")
                return status_code, headers, _read_response(response, deadline), normalized
    except uploads.UploadRefused:
        raise
    except (httpx.HTTPError, OSError) as exc:
        if deadline is not None and time.monotonic() >= deadline:
            reason = _TOO_SLOW
        elif _is_certificate_verification_error(exc):
            reason = "The website's security certificate could not be verified."
        elif isinstance(exc, (httpx.TimeoutException, httpx.ConnectError)):
            reason = "The website could not be reached because of a network error or timeout."
            if _proxy_setting():
                reason += (f" This server has a company proxy set ({_proxy_setting()}), but web pages are read without it, "
                           "so only sites the server reaches directly can be read.")
        else:
            reason = "The website could not be fetched."
        raise uploads.UploadRefused(reason) from exc


def _is_certificate_verification_error(exc: BaseException) -> bool:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        current = current.__cause__ or current.__context__
    return "CERTIFICATE_VERIFY_FAILED" in str(exc).upper()


def _proxy_setting() -> str:
    """The name of the variable that sets a proxy, never its value: the value can hold a user name and a password."""
    names = ("HTTPS_PROXY", "ALL_PROXY", "HTTP_PROXY")
    return next((name for name in [*names, *(n.lower() for n in names)] if os.getenv(name)), "")


def _follow_redirects(url: str, deadline: float | None = None, allow_robots_4xx: bool = False) -> tuple[int, dict[str, str], bytes, str]:
    current = _validate_and_resolve(url, deadline)[0]
    for redirect_count in range(MAX_REDIRECTS + 1):
        status_code, headers, body, final_url = _fetch_once(current, deadline, allow_robots_4xx)
        if status_code not in _REDIRECT_STATUSES:
            return status_code, headers, body, final_url
        location = headers.get("location")
        if not location:
            raise uploads.UploadRefused("The website returned a redirect without a destination.")
        if redirect_count == MAX_REDIRECTS:
            raise uploads.UploadRefused("The website redirected too many times.")
        current = _validate_and_resolve(urljoin(final_url, location), deadline)[0]
    raise uploads.UploadRefused("The website redirected too many times.")


def _check_robots(url: str, deadline: float | None = None) -> RobotFileParser | None:
    parsed = urlsplit(url)
    robots_url = urlunsplit((parsed.scheme, parsed.netloc, "/robots.txt", "", ""))
    status_code, _, body, _ = _follow_redirects(robots_url, deadline, allow_robots_4xx=True)
    if status_code in {404, 410}:
        return None
    if 400 <= status_code < 500 and status_code not in {401, 403, 429}:
        return None
    if status_code != 200:
        raise uploads.UploadRefused("The website's robots.txt could not be checked.")
    parser = RobotFileParser()
    parser.set_url(robots_url)
    parser.parse(body.decode("utf-8", errors="replace").splitlines())
    return parser


def _visible_text(html_or_text: str) -> str:
    without_hidden = re.sub(
        r"(?is)<(?:script|style|noscript|svg|nav|header|footer|aside)\b[^>]*>.*?</(?:script|style|noscript|svg|nav|header|footer|aside)>",
        " ",
        html_or_text,
    )
    return " ".join(re.sub(r"<[^>]+>", " ", without_hidden).split())


def _check_access_gates(html_or_text: str) -> None:
    lower = html_or_text.casefold()
    class_script = " ".join(re.findall(r"(?i)\bclass\s*=\s*[\"'][^\"']*[\"']", html_or_text))
    class_script += " " + " ".join(re.findall(r"(?i)<script\b[^>]*\bsrc\s*=\s*[\"'][^\"']*[\"']", html_or_text))
    gate_text = class_script.casefold()
    visible = _visible_text(html_or_text)
    short = len(visible) < 500
    if short and any(marker in gate_text for marker in _GATE_MARKERS):
        raise uploads.UploadRefused("The webpage shows an anti-bot or CAPTCHA check and was not read.")
    if short and re.search(r"<input\b[^>]*\btype\s*=\s*['\"]?password\b", lower):
        raise uploads.UploadRefused("The webpage requires a login and was not read.")
    if short and any(marker in " ".join(visible.casefold().split()) for marker in _LOGIN_MARKERS):
        raise uploads.UploadRefused("The webpage requires login or subscription access and was not read.")


def fetch_official_url(url: str) -> tuple[str, str, bytes]:
    """Fetch a public page respectfully and return its source URL, Markdown filename and UTF-8 content."""
    deadline = time.monotonic() + _FETCH_SECONDS
    source_url = _validate_and_resolve(url, deadline)[0]
    current = source_url
    robots_by_origin: dict[str, RobotFileParser | None] = {}
    for redirect_count in range(MAX_REDIRECTS + 1):
        current = _validate_and_resolve(current, deadline)[0]
        parts = urlsplit(current)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in robots_by_origin:
            robots_by_origin[origin] = _check_robots(current, deadline)
        parser = robots_by_origin[origin]
        if parser is not None and not parser.can_fetch(USER_AGENT, current):
            raise uploads.UploadRefused("This webpage disallows automated reading via robots.txt.")
        status_code, headers, body, final_url = _fetch_once(current, deadline)
        if status_code in _REDIRECT_STATUSES:
            location = headers.get("location")
            if not location:
                raise uploads.UploadRefused("The website returned a redirect without a destination.")
            if redirect_count == MAX_REDIRECTS:
                raise uploads.UploadRefused("The website redirected too many times.")
            current = urljoin(final_url, location)  # checked at the top of the loop, inside the same deadline
            continue
        if status_code != 200:
            raise uploads.UploadRefused("The webpage could not be found.")
        content_type = headers.get("content-type", "")
        charset = re.search(r"(?i)(?:^|;)\s*charset=([a-z0-9._-]+)", content_type)
        encoding = charset.group(1) if charset else "utf-8"
        try:
            page = body.decode(encoding, errors="replace")
        except LookupError:
            page = body.decode("utf-8", errors="replace")
        _check_access_gates(page)
        markdown, filename = extract_url_markdown(final_url, page, plain_text=content_type == "text/plain")
        markdown_bytes = markdown.encode("utf-8")
        if len(markdown_bytes) > uploads.MAX_BYTES:
            raise uploads.UploadRefused("The webpage is larger than the upload size limit.")
        return source_url, filename, markdown_bytes
    raise uploads.UploadRefused("The website redirected too many times.")
