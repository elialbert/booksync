from ipaddress import ip_network
from types import SimpleNamespace

import pytest

from booksync.web.session import is_https


def request(headers: list[tuple[bytes, bytes]], peer="10.0.0.5", scheme="http"):
    from starlette.requests import Request

    scope = {
        "type": "http",
        "scheme": scheme,
        "method": "GET",
        "path": "/",
        "query_string": b"",
        "headers": headers,
        "client": (peer, 1234),
        "server": ("testserver", 80),
        "app": SimpleNamespace(
            state=SimpleNamespace(
                settings=SimpleNamespace(trusted_proxies=[ip_network("10.0.0.0/8")])
            )
        ),
    }
    return Request(scope)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("https", True),
        ("http, https", True),
        ("https, http", False),
        ("https,HTTPS", True),
        ("http", False),
    ],
)
def test_is_https_uses_last_forwarded_proto_hop(value, expected):
    assert is_https(request([(b"x-forwarded-proto", value.encode())])) is expected


def test_is_https_joins_repeated_headers_and_ignores_untrusted_peers():
    repeated = request(
        [(b"x-forwarded-proto", b"https"), (b"x-forwarded-proto", b"http")]
    )
    assert is_https(repeated) is False
    assert (
        is_https(request([(b"x-forwarded-proto", b"https")], peer="8.8.8.8")) is False
    )
