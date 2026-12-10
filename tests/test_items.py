import pytest

from tftp.items import canonicalize_url, clean_text, excerpt, normalize_title


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://Example.com/a/b/?utm_source=x&id=5#frag", "https://example.com/a/b?id=5"),
        ("http://www.example.com:80/a//b/", "https://example.com/a/b"),
        ("https://example.com/?b=2&a=1&fbclid=zzz", "https://example.com/?a=1&b=2"),
        ("https://example.com:8443/x", "https://example.com:8443/x"),
        ("https://example.com", "https://example.com/"),
    ],
)
def test_canonicalize(raw, expected):
    assert canonicalize_url(raw) == expected


def test_meaningful_params_kept_distinct():
    assert canonicalize_url("https://x.gov/doc?id=1") != canonicalize_url("https://x.gov/doc?id=2")


def test_text_helpers():
    assert clean_text("<p>Flock &amp; ALPR\n\n news</p>") == "Flock & ALPR news"
    assert normalize_title("Flock Safety\u2019s New Dr\u00f4ne \u2014 Announced!") == (
        "flock safety s new drone announced"
    )
    long = "word " * 300
    out = excerpt(long, limit=50)
    assert len(out) <= 51 and out.endswith("…")
