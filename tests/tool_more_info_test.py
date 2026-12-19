"""More Info activation validates URLs before building the assistant prompt."""

import pytest

from born_portal.tool.routes import _more_info_urls


def test_accepts_http_and_https_event_urls():
    assert _more_info_urls("https://event/a", "") == (
        "https://event/a",
        ["https://event/a"],
    )
    assert _more_info_urls(
        "http://event/a", "https://event/a\nhttp://other/b"
    ) == ("http://event/a", ["https://event/a", "http://other/b"])


@pytest.mark.parametrize(
    "event_url,links",
    [
        ("javascript:alert(1)", ""),
        ("https://event/a", "javascript:alert(1)"),
        ("ftp://event/a", ""),
        ("https://event/a", "https://event/a\nfile:///etc/passwd"),
        ("/relative", ""),
        ("https://", ""),
    ],
)
def test_rejects_non_http_urls(event_url, links):
    assert _more_info_urls(event_url, links) is None
