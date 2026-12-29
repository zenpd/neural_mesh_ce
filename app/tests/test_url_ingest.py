"""Official website ingestion is public-HTTPS-only, robots-aware and uses the normal upload/index path."""
from __future__ import annotations

import hashlib
import io
import ipaddress
import re
import socket
import sqlite3
import ssl
import threading
import time

import httpx
import numpy as np
import pytest

from api.auth import issue_poc_token
from api.main import app
from fastapi.testclient import TestClient
from knowledge import embedder
from mcp_nodes.auth import CallerContext
from mcp_nodes.server import load_node_config, search_node
from services import url_ingest, uploads
from tests.test_uploads import DATA, mesh  # noqa: F401 - mesh fixture isolates contribution data


BASE = "/api/v1/mesh/uploads"
URL = "https://docs.neuralmesh.org/rotor-inspection"
PUBLIC_IP = "93.184.216.34"


def _headers(company: str, roles: tuple[str, ...]) -> dict[str, str]:
    token = issue_poc_token({
        "sub": f"url-test-{company}",
        "email": f"{company}@example.test",
        "company": company,
        "roles": list(roles),
    })
    return {"Authorization": f"Bearer {token}"}


ADMIN = _headers("zensar", ("group_user", "mesh_admin"))
USER = _headers("ceat", ("group_user",))


def _mock_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def getaddrinfo(host: str, port: int, **kwargs):
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = ipaddress.ip_address(PUBLIC_IP)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (str(address), port))]

    monkeypatch.setattr(url_ingest.socket, "getaddrinfo", getaddrinfo)


def _mock_http(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    _mock_dns(monkeypatch)

    def make_client(hostname: str, addresses: tuple[str, ...], deadline: float | None = None) -> httpx.Client:
        assert hostname == "docs.neuralmesh.org"
        assert addresses == (PUBLIC_IP,)
        return httpx.Client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
            timeout=20.0,
            headers={"User-Agent": url_ingest.USER_AGENT},
            trust_env=False,
        )

    monkeypatch.setattr(url_ingest, "_make_client", make_client)


def _response(request: httpx.Request, status: int, body: str = "", content_type: str = "text/html", **headers) -> httpx.Response:
    return httpx.Response(
        status,
        headers={"content-type": content_type, **headers},
        stream=httpx.ByteStream(body.encode("utf-8")),
        request=request,
    )


@pytest.mark.parametrize("url", [
    "http://docs.neuralmesh.org/page",
    "ftp://docs.neuralmesh.org/page",
    "https://localhost/page",
    "https://127.0.0.1/page",
    "https://0.0.0.0/page",
    "https://[::1]/page",
    "https://169.254.169.254/latest/meta-data",
    "https://example.com/page",
    "https://example.org/page",
    "https://example.net/page",
    "https://corp.local/page",
    "https://corp.internal/page",
    "https://corp.test/page",
    "https://corp.invalid/page",
    "https://corp.localhost/page",
    "file:///etc/passwd",
    "javascript:alert(1)",
    "https://user:pass@docs.neuralmesh.org/page",
])
def test_insecure_placeholder_and_local_urls_are_refused(url: str):
    with pytest.raises(uploads.UploadRefused):
        url_ingest.validate_official_url(url)


def test_every_dns_answer_must_be_public(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(url_ingest.socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (PUBLIC_IP, 443)),
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.7", 443)),
    ])
    with pytest.raises(uploads.UploadRefused, match="non-public address"):
        url_ingest.validate_official_url(URL)


def test_ssl_verify_prefers_configured_ca_files(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SSL_CERT_FILE", r"C:\trust\system-roots.pem")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", r"C:\trust\requests-roots.pem")
    assert url_ingest._ssl_verify() == r"C:\trust\system-roots.pem"

    monkeypatch.delenv("SSL_CERT_FILE")
    assert url_ingest._ssl_verify() == r"C:\trust\requests-roots.pem"


def test_ssl_verify_loads_windows_roots_when_available(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)

    class TestContext:
        loaded_purposes = []

        def load_default_certs(self, purpose):
            self.loaded_purposes.append(purpose)

    context = TestContext()
    monkeypatch.setattr(url_ingest.ssl, "create_default_context", lambda: context)
    monkeypatch.setattr(url_ingest.ssl, "enum_certificates", lambda store_name: [], raising=False)
    assert url_ingest._ssl_verify() is context
    assert context.loaded_purposes == [ssl.Purpose.SERVER_AUTH]


def test_default_ssl_context_requires_certificate_and_hostname_verification(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    context = url_ingest._ssl_verify()
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_real_httpx_transport_uses_the_validated_addresses_and_verifies_tls(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    context = ssl.create_default_context()
    monkeypatch.setattr(url_ingest, "_ssl_verify", lambda: context)
    client = url_ingest._make_client("docs.neuralmesh.org", (PUBLIC_IP,))
    try:
        backend = client._transport._pool._network_backend
        transport_context = client._transport._pool._ssl_context
        assert isinstance(backend, url_ingest._PinnedBackend)
        assert client.timeout.read == 20.0
        assert client.headers["user-agent"] == url_ingest.USER_AGENT
        assert client.headers["accept-encoding"] == "identity"
        assert transport_context is context
        assert transport_context.verify_mode == ssl.CERT_REQUIRED
        assert transport_context.check_hostname is True
    finally:
        client.close()


@pytest.mark.parametrize("failure, expected", [
    ("tls", "The website's security certificate could not be verified."),
    ("connect", "The website could not be reached because of a network error or timeout."),
    ("timeout", "The website could not be reached because of a network error or timeout."),
])
def test_tls_and_network_errors_have_clear_refusals(monkeypatch: pytest.MonkeyPatch, failure: str, expected: str):
    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "tls":
            exc = httpx.ConnectError("CERTIFICATE_VERIFY_FAILED", request=request)
            exc.__cause__ = ssl.SSLCertVerificationError("certificate verify failed")
            raise exc
        if failure == "timeout":
            raise httpx.ConnectTimeout("connection timed out", request=request)
        raise httpx.ConnectError("connection refused", request=request)

    _mock_http(monkeypatch, handler)
    with pytest.raises(uploads.UploadRefused, match=re.escape(expected)):
        url_ingest.fetch_official_url(URL)


@pytest.mark.parametrize("status", [401, 403, 429])
def test_access_denials_have_a_clear_refusal(monkeypatch: pytest.MonkeyPatch, status: int):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _response(request, 404, "", "text/plain")
        return _response(request, status)

    _mock_http(monkeypatch, handler)
    with pytest.raises(uploads.UploadRefused, match="This website blocked automated reading or requires sign-in."):
        url_ingest.fetch_official_url(URL)


def test_domain_allowlist_rejects_a_nonmatching_official_domain(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("NEURALMESH_ALLOWED_URL_DOMAINS", "zensar.com, ceat.com")
    with pytest.raises(uploads.UploadRefused, match="allowlist"):
        url_ingest.validate_official_url(URL)


def test_robots_disallow_refuses_page_and_http_headers_are_transparent(monkeypatch: pytest.MonkeyPatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/robots.txt":
            return _response(request, 200, "User-agent: *\nDisallow: /rotor-inspection", "text/plain")
        return _response(request, 200, "<html><title>Rotor</title><p>inspection</p></html>")

    _mock_http(monkeypatch, handler)
    with pytest.raises(uploads.UploadRefused, match="robots.txt"):
        url_ingest.fetch_official_url(URL)
    assert len(seen) == 1
    assert seen[0].headers["user-agent"] == url_ingest.USER_AGENT


def test_redirect_to_private_ip_returns_422_before_request(monkeypatch: pytest.MonkeyPatch, mesh):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        if request.url.path == "/robots.txt":
            return _response(request, 404, "", "text/plain")
        return _response(request, 302, "", "text/html", location="https://127.0.0.1/private")

    _mock_http(monkeypatch, handler)
    response = TestClient(app).post(f"{BASE}/url/suggest", json={"url": URL}, headers=ADMIN)
    assert response.status_code == 422
    assert "IP address" in response.json()["detail"]
    assert all(request.host != "127.0.0.1" for request in seen)


def test_fetch_extracts_clean_markdown_title_headings_lists_and_tables(monkeypatch: pytest.MonkeyPatch):
    page = """<!doctype html><html><head><title>Rotor Inspection Guide</title>
      <script>secret script</script></head><body><nav>ignore navigation</nav>
      <h1>Monthly Rotor Inspection</h1><p>Check before starting.</p>
      <ul><li>Isolate power</li><li>Record vibration</li></ul>
      <table><thead><tr><th>Interval</th><th>Action</th></tr></thead>
      <tbody><tr><td>Monthly</td><td>Measure vibration</td></tr></tbody></table>
      <footer>ignore footer</footer></body></html>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _response(request, 404, "", "text/plain")
        return _response(request, 200, page)

    _mock_http(monkeypatch, handler)
    source_id, filename, content = url_ingest.fetch_official_url(URL)
    markdown = content.decode("utf-8")
    assert source_id == URL
    assert filename == "rotor-inspection-guide.md"
    assert "# Rotor Inspection Guide" in markdown
    assert "##" not in markdown and "# Monthly Rotor Inspection" in markdown
    assert "- Isolate power" in markdown and "- Record vibration" in markdown
    assert "| Interval | Action |" in markdown and "| --- | --- |" in markdown
    assert "| Monthly | Measure vibration |" in markdown
    assert "secret script" not in markdown and "ignore navigation" not in markdown and "ignore footer" not in markdown


def test_br_and_block_boundaries_are_spaced_and_td_then_th_closes_td():
    markdown, _ = url_ingest.extract_url_markdown(
        URL,
        "<p>Limit 4.2<br>Stop the drive</p><div>One</div><div>Two</div>"
        "<table><tr><td>Left<th>Right</table>",
    )
    assert "Limit 4.2 Stop the drive" in markdown
    assert "One Two" in markdown
    assert "| Left | Right |" in markdown


def test_plain_text_page_is_kept_exactly():
    text = "First line\r\nSecond line\n\n  indented"
    markdown, filename = url_ingest.extract_url_markdown(URL, text, plain_text=True)
    assert markdown == text
    assert filename == "rotor-inspection.md"


def test_1200_unclosed_divs_are_refused_as_too_deep():
    with pytest.raises(uploads.UploadRefused, match="nested too deeply"):
        url_ingest.extract_url_markdown(URL, "<div>" * 1200 + "text")


def test_long_article_with_hcaptcha_sentence_is_not_refused():
    page = '<div class="hcaptcha">marker</div>' + ("Article text. " * 40)
    url_ingest._check_access_gates(page)


def test_short_hcaptcha_page_is_refused():
    with pytest.raises(uploads.UploadRefused, match="anti-bot"):
        url_ingest._check_access_gates('<div class="hcaptcha">Check</div>')


def test_short_password_and_login_pages_are_refused():
    with pytest.raises(uploads.UploadRefused, match="login"):
        url_ingest._check_access_gates('<input type="password">')
    with pytest.raises(uploads.UploadRefused, match="login"):
        url_ingest._check_access_gates("Sign in to continue")


def test_long_article_with_login_sentence_is_not_refused():
    url_ingest._check_access_gates("Sign in to continue. " + ("Article text. " * 40))


def test_content_encoding_is_refused(monkeypatch: pytest.MonkeyPatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _response(request, 404, "", "text/plain")
        return _response(request, 200, "compressed", "text/html", **{"content-encoding": "gzip"})

    _mock_http(monkeypatch, handler)
    with pytest.raises(uploads.UploadRefused, match="compressed"):
        url_ingest.fetch_official_url(URL)


def test_an_answer_marked_as_not_compressed_is_read_and_a_missing_robots_file_may_be_anything(monkeypatch: pytest.MonkeyPatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _response(request, 404, "no", "text/plain", **{"content-encoding": "gzip"})
        return _response(request, 200, "<p>article</p>", **{"content-encoding": "identity"})

    _mock_http(monkeypatch, handler)
    assert b"article" in url_ingest.fetch_official_url(URL)[2]


def test_words_stay_apart_and_a_nested_list_keeps_its_points():
    markdown, _ = url_ingest.extract_url_markdown(
        URL, "Limit 4.2<br>Stop the drive<table><tr><td><p>Seal</p><p>K2</p></td></tr></table>"
             "<ul><li>Outer<ul><li>Inner</li></ul></li><li>Next</li></ul>")
    assert "Limit 4.2 Stop the drive" in markdown and "| Seal K2 |" in markdown
    assert "- Outer\n- Inner\n- Next" in markdown


@pytest.mark.parametrize("address", ["224.0.0.1", "64:ff9b::7f00:1", "64:ff9b::a00:7", "::ffff:127.0.0.1"])
def test_multicast_and_translated_private_addresses_are_refused(monkeypatch: pytest.MonkeyPatch, address: str):
    monkeypatch.setattr(url_ingest.socket, "getaddrinfo",
                        lambda *args, **kwargs: [(socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))])
    with pytest.raises(uploads.UploadRefused, match="non-public address"):
        url_ingest.validate_official_url(URL)


def test_a_site_that_sends_its_headers_byte_by_byte_is_left_at_the_deadline(monkeypatch: pytest.MonkeyPatch):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]

    def drip():
        connection, _ = server.accept()
        connection.recv(2000)
        try:
            for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"a" * 30:
                connection.send(bytes([byte]))
                time.sleep(0.1)
        except OSError:
            pass
        finally:
            connection.close()

    threading.Thread(target=drip, daemon=True).start()
    # a local stand-in for a public site: the address check is left out, the connection is the real one
    monkeypatch.setattr(url_ingest, "_validate_and_resolve",
                        lambda url, deadline=None: (f"http://docs.neuralmesh.org:{port}/", "docs.neuralmesh.org", ("127.0.0.1",)))
    started = time.monotonic()
    with pytest.raises(uploads.UploadRefused, match="within 60 seconds"):
        url_ingest._fetch_once(URL, started + 0.5)
    assert time.monotonic() - started < 2
    server.close()


def test_redirect_to_forbidden_same_origin_page_is_refused(monkeypatch: pytest.MonkeyPatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _response(request, 200, "User-agent: *\nDisallow: /private/doc", "text/plain")
        if request.url.path == "/go":
            return _response(request, 302, "", "text/html", location="/private/doc")
        return _response(request, 200, "<p>not reached</p>")

    _mock_http(monkeypatch, handler)
    with pytest.raises(uploads.UploadRefused, match="robots.txt"):
        url_ingest.fetch_official_url("https://docs.neuralmesh.org/go")


def test_robots_410_is_treated_as_no_robots(monkeypatch: pytest.MonkeyPatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _response(request, 410, "", "text/plain")
        return _response(request, 200, "<p>article</p>")

    _mock_http(monkeypatch, handler)
    source_url, _, content = url_ingest.fetch_official_url(URL)
    assert source_url == URL and b"article" in content


def test_international_domain_is_refused():
    with pytest.raises(uploads.UploadRefused, match="plain ASCII"):
        url_ingest.validate_official_url("https://faß.de/page")


@pytest.mark.parametrize("proxy", ["https://user:secret@proxy.corp.example:8443", "http://user:se/cret@proxy.corp.example:8080",
                                   "http://user:se#cret@proxy.corp.example:8080"])
def test_the_refusal_says_the_proxy_is_not_used_and_shows_nothing_of_its_address(monkeypatch: pytest.MonkeyPatch, proxy: str):
    monkeypatch.setenv("HTTPS_PROXY", proxy)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    _mock_http(monkeypatch, handler)
    with pytest.raises(uploads.UploadRefused, match=r"read without it") as refused:
        url_ingest.fetch_official_url(URL)
    assert "HTTPS_PROXY" in str(refused.value)
    assert not any(part in str(refused.value) for part in ("user:", "secret", "cret", "proxy.corp"))


def test_read_response_honours_the_whole_fetch_deadline(monkeypatch: pytest.MonkeyPatch):
    response = httpx.Response(
        200,
        headers={"content-length": "1"},
        stream=httpx.ByteStream(b"x"),
        request=httpx.Request("GET", URL),
    )
    monotonic = iter([101.0])
    monkeypatch.setattr(url_ingest.time, "monotonic", lambda: next(monotonic))
    with pytest.raises(uploads.UploadRefused, match="within 60 seconds"):
        url_ingest._read_response(response, deadline=100.0)


def test_one_byte_each_second_is_refused_at_the_whole_fetch_deadline(monkeypatch: pytest.MonkeyPatch):
    class SlowStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"x"
            yield b"y"

    response = httpx.Response(
        200,
        headers={"content-length": "2"},
        stream=SlowStream(),
        request=httpx.Request("GET", URL),
    )
    monotonic = iter([99.0, 161.0])
    monkeypatch.setattr(url_ingest.time, "monotonic", lambda: next(monotonic))
    with pytest.raises(uploads.UploadRefused, match="within 60 seconds"):
        url_ingest._read_response(response, deadline=100.0)


def test_long_url_source_id_is_hashed():
    from services.uploads import url_source_id
    source_url = "https://docs.neuralmesh.org/" + ("x" * 250)
    source_id = url_source_id(source_url)
    assert source_id == "url:" + hashlib.sha256(source_url.encode("utf-8")).hexdigest()
    assert len(source_id) <= 200


@pytest.mark.parametrize("page, detail", [
    ('<div class="cf-turnstile">Check</div>', "anti-bot"),
    ('<div class="g-recaptcha">Check</div>', "anti-bot"),
    ('<div class="hcaptcha">Check</div>', "anti-bot"),
    ('<input type="password">', "login"),
    ("Sign in to continue", "login"),
])
def test_access_gates_are_refused_without_bypassing_them(monkeypatch: pytest.MonkeyPatch, page: str, detail: str):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _response(request, 404, "", "text/plain")
        return _response(request, 200, page)

    _mock_http(monkeypatch, handler)
    with pytest.raises(uploads.UploadRefused, match=detail):
        url_ingest.fetch_official_url(URL)


@pytest.mark.parametrize("path", ["/url/suggest", "/url"])
def test_non_admin_cannot_suggest_or_add_website_urls(path: str):
    response = TestClient(app).post(f"{BASE}{path}", json={"url": URL, "node_id": "ceat", "datapoint": "E-01"}, headers=USER)
    assert response.status_code == 403


@pytest.mark.parametrize("url", [
    "http://docs.neuralmesh.org/",
    "ftp://docs.neuralmesh.org/",
    "https://localhost/",
    "https://127.0.0.1/",
    "https://169.254.169.254/latest/meta-data",
    "https://example.com/",
    "https://corp.local/",
])
def test_admin_api_refuses_insecure_and_fake_urls(url: str, mesh):
    response = TestClient(app).post(f"{BASE}/url/suggest", json={"url": url}, headers=ADMIN)
    assert response.status_code == 422, response.text


def test_suggest_endpoint_refuses_allowlist_mismatch_and_robots_blocks(monkeypatch: pytest.MonkeyPatch, mesh):
    client = TestClient(app)
    monkeypatch.setenv("NEURALMESH_ALLOWED_URL_DOMAINS", "zensar.com")
    mismatch = client.post(f"{BASE}/url/suggest", json={"url": URL}, headers=ADMIN)
    assert mismatch.status_code == 422 and "allowlist" in mismatch.json()["detail"]

    monkeypatch.delenv("NEURALMESH_ALLOWED_URL_DOMAINS")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _response(request, 200, "User-agent: *\nDisallow: /", "text/plain")
        return _response(request, 200, "<html><title>Never fetched</title></html>")

    _mock_http(monkeypatch, handler)
    refused = client.post(f"{BASE}/url/suggest", json={"url": URL}, headers=ADMIN)
    assert refused.status_code == 422
    assert "robots.txt" in refused.json()["detail"]


def test_add_refuses_when_page_changed_since_suggest(monkeypatch: pytest.MonkeyPatch, mesh):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _response(request, 404, "", "text/plain")
        return _response(
            request,
            200,
            "<html><title>Changed page</title><p>article text long enough for upload suggestions</p></html>",
        )

    _mock_http(monkeypatch, handler)
    client = TestClient(app)
    suggested = client.post(
        f"{BASE}/url/suggest",
        json={"url": URL, "node_id": "ceat", "datapoint": "O-01"},
        headers=ADMIN,
    )
    assert suggested.status_code == 200, suggested.text
    response = client.post(
        f"{BASE}/url",
        json={
            "url": URL,
            "node_id": "ceat",
            "datapoint": "O-01",
            "kind": "note",
            "title": "Changed page",
            "graph_name": "Changed page",
            "keep_both": True,
            "synthetic": True,
            "text_hash": "0" * 64,
        },
        headers=ADMIN,
    )
    assert response.status_code == 422
    assert "page changed" in response.json()["detail"].casefold()


def _deterministic_embeddings(texts: list[str]) -> np.ndarray:
    rows = np.zeros((len(texts), embedder.DIMENSIONS), dtype=np.float32)
    for row, text in enumerate(texts):
        for word in re.findall(r"[a-z0-9]+", text.casefold()):
            index = int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big") % embedder.DIMENSIONS
            rows[row, index] += 1
        norm = np.linalg.norm(rows[row])
        if norm:
            rows[row] /= norm
    return rows


def test_mocked_page_indexes_searches_and_deduplicates_revisions(monkeypatch: pytest.MonkeyPatch, mesh):
    monkeypatch.setattr(embedder, "available", lambda: True)
    monkeypatch.setattr(embedder, "embed_many", _deterministic_embeddings)
    monkeypatch.setattr(embedder, "embed", _deterministic_embeddings)
    page = {"html": """<html><head><title>Rotor Inspection Procedure</title></head><body>
      <h1>Rotor Inspection Procedure</h1><h2>Monthly checks</h2>
      <p>Measure the rotor bearing vibration with the portable vibrometer before operation.</p>
      <ul><li>Isolate the drive motor before opening the guard.</li>
      <li>Record the bearing vibration in millimetres per second.</li></ul>
      <table><tr><th>Interval</th><th>Limit</th></tr>
      <tr><td>Monthly</td><td>Vibration must stay below 4.2 mm/s</td></tr></table>
      </body></html>"""}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return _response(request, 404, "", "text/plain")
        return _response(request, 200, page["html"])

    _mock_http(monkeypatch, handler)
    client = TestClient(app)
    suggested = client.post(
        f"{BASE}/url/suggest",
        json={"url": URL, "node_id": "ceat", "datapoint": "O-01"},
        headers=ADMIN,
    )
    assert suggested.status_code == 200, suggested.text
    assert suggested.json()["url"] == URL and suggested.json()["chars"] > 0
    fields = {
        "url": URL,
        "node_id": "ceat",
        "datapoint": "O-01",
        "kind": "note",
        "title": "Rotor Inspection Procedure",
        "tags": ["rotor", "inspection"],
        "graph_name": "Rotor inspection",
        "keep_both": True,
        "synthetic": True,
    }
    first_response = client.post(f"{BASE}/url", json=fields, headers=ADMIN)
    assert first_response.status_code == 201, first_response.text
    first = first_response.json()
    assert first["source_id"] == URL and first["ingestion"]["outcome"] == "INDEXED"
    assert first["upload"]["format"] == "markdown"
    assert first["rebuild"]["vectors"] is not None and first["rebuild"]["vectors"] > 0

    assert first["graph"] is not None and first["context_graph"]["name"] == "Rotor inspection"
    graph_view = client.get(f"{BASE}/graphs/{first['context_graph']['id']}", headers=ADMIN)
    assert graph_view.status_code == 200 and first["document"]["id"] in graph_view.json()["documents"]
    index_db = sqlite3.connect(DATA / "ceat" / "index.db")
    try:
        indexed = index_db.execute("SELECT COUNT(*) FROM idx WHERE doc_id LIKE ?", (first["document"]["id"] + "%",)).fetchone()[0]
    finally:
        index_db.close()
    assert indexed > 0
    config = load_node_config("ceat", DATA)
    caller = CallerContext("url-test", "ceat", frozenset({"group_user"}), "problem_solving")
    found = search_node(config, caller, "What is the monthly rotor vibration limit?", "problem_solving", mode="RAG")["results"]
    assert any(first["document"]["id"] in result["doc_id"] and "4.2 mm/s" in result["text"] for result in found)

    fields.pop("graph_name")
    fields["graph_id"] = first["context_graph"]["id"]
    retry = client.post(f"{BASE}/url", json=fields, headers=ADMIN)
    assert retry.status_code == 201, retry.text
    assert retry.json()["ingestion"]["outcome"] == "UNCHANGED"
    assert retry.json()["document"]["id"] == first["document"]["id"]

    page["html"] = page["html"].replace("4.2 mm/s", "3.5 mm/s")
    revision = client.post(f"{BASE}/url", json=fields, headers=ADMIN)
    assert revision.status_code == 201, revision.text
    current = revision.json()
    assert current["ingestion"]["outcome"] == "NEW_REVISION"
    assert current["document"]["supersedes"] == first["document"]["id"]
    found_updated = search_node(
        load_node_config("ceat", DATA),
        caller,
        "What is the updated monthly rotor vibration limit?",
        "problem_solving",
        mode="RAG",
    )["results"]
    assert any(current["document"]["id"] in result["doc_id"] and "3.5 mm/s" in result["text"] for result in found_updated)


def test_a_page_has_versions_in_one_company_and_is_new_to_another(monkeypatch: pytest.MonkeyPatch, mesh):
    page = {"text": ""}
    monkeypatch.setattr(url_ingest, "fetch_official_url", lambda url: (URL, "rotor-inspection.md", page["text"].encode()))
    client = TestClient(app)

    def add(limit, node, **fields):
        page["text"] = f"# Rotor inspection\n\nThe bearing vibration of the rotor stays below {limit} millimetres each second at the monthly check."
        read = client.post(f"{BASE}/url/suggest", json={"url": URL, "node_id": node}, headers=ADMIN)
        assert read.status_code == 200, read.text
        same = read.json()["same_url"]
        replaces = {"replaces": same["id"]} if same else {"graph_name": "Rotor inspection"}
        added = client.post(f"{BASE}/url", json={"url": URL, "node_id": node, "synthetic": True, **replaces, **fields}, headers=ADMIN)
        assert added.status_code == 201, added.text
        return same, added.json()

    first = add("4.5", "ceat")[1]
    second = add("4.0", "ceat")[1]
    same, third = add("3.5", "ceat")
    assert same["id"] == second["document"]["id"] and third["revision_number"] == 3
    assert third["document"]["datapoint"] == first["document"]["datapoint"]
    same, other = add("3.0", "kec")
    assert same is None and other["node_id"] == "kec" and other["revision_number"] == 1
    assert other["context_graph"]["id"] == first["context_graph"]["id"]
