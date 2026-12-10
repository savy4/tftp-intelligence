import httpx
import pytest

from tftp.net import (
    ResponseTooLargeError,
    UnsafeURLError,
    check_url,
    is_public_ip,
    safe_get,
)


def public_resolver(host):
    return {
        "example.com": ["93.184.215.14"],
        "evil.test": ["10.0.0.5"],
        "other.example": ["93.184.215.15"],
    }[host]


@pytest.mark.parametrize(
    "addr",
    [
        "127.0.0.1",
        "10.1.2.3",
        "192.168.0.1",
        "169.254.169.254",
        "::1",
        "fc00::1",
        "0.0.0.0",
        "::ffff:127.0.0.1",
        "100.64.0.1",
    ],
)
def test_non_public_ips(addr):
    assert not is_public_ip(addr)


def test_public_ip():
    assert is_public_ip("93.184.215.14")


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/",
        "http://user:pw@example.com/",
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data",
        "http://evil.test/",
        "http:///nohost",
    ],
)
def test_check_url_rejects(url):
    with pytest.raises(UnsafeURLError):
        check_url(url, public_resolver)


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def test_safe_get_ok():
    client = _client(lambda req: httpx.Response(200, text="hello"))
    res = safe_get("https://example.com/feed", client=client, resolver=public_resolver)
    assert res.text == "hello"
    assert res.status_code == 200


def test_redirect_to_private_address_blocked():
    def handler(req):
        return httpx.Response(302, headers={"location": "http://evil.test/admin"})

    with pytest.raises(UnsafeURLError, match="non-public"):
        safe_get("https://example.com/", client=_client(handler), resolver=public_resolver)


def test_relative_redirect_followed():
    def handler(req):
        if req.url.path == "/old":
            return httpx.Response(301, headers={"location": "/new"})
        return httpx.Response(200, text="moved")

    res = safe_get("https://example.com/old", client=_client(handler), resolver=public_resolver)
    assert res.url == "https://example.com/new"


def test_redirect_loop_limited():
    def handler(req):
        return httpx.Response(302, headers={"location": "https://other.example/x"})

    with pytest.raises(UnsafeURLError, match="redirects"):
        safe_get("https://example.com/", client=_client(handler), resolver=public_resolver)


def test_declared_size_limit():
    def handler(req):
        return httpx.Response(200, headers={"content-length": "999999999"}, content=b"x")

    with pytest.raises(ResponseTooLargeError):
        safe_get("https://example.com/", client=_client(handler), resolver=public_resolver)


def test_streamed_size_limit():
    def handler(req):
        return httpx.Response(200, content=b"x" * 5000)

    with pytest.raises(ResponseTooLargeError):
        safe_get(
            "https://example.com/",
            client=_client(handler),
            resolver=public_resolver,
            max_bytes=1000,
        )
