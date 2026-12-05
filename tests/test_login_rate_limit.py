from ipaddress import ip_network

import pytest
from fastapi.testclient import TestClient

from booksync.auth import rate_limit
from booksync.auth.rate_limit import LoginRateLimiter
from booksync.errors import ApiError


def attempt(client: TestClient, username: str = "unknown", ip: str | None = None):
    return client.post(
        "/v1/auth/login",
        json={
            "username": username,
            "password": "incorrect",
            "device": {"name": "Phone", "platform": "ios"},
        },
        headers={"X-Forwarded-For": ip} if ip else {},
    )


@pytest.fixture
def cheap_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    # Real Argon2 behavior is exercised in test_auth; focus here on limiter policy.
    monkeypatch.setattr("booksync.auth.login.verify_password", lambda *_: False)


def test_username_limit_and_window(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: now[0])
    limiter = LoginRateLimiter()
    for index in range(10):
        limiter.check("ELI", f"192.0.2.{index}")
        limiter.record_failure("eli", f"192.0.2.{index}")
    with pytest.raises(ApiError) as error:
        limiter.check("Eli", "192.0.2.99")
    assert error.value.status == 429
    assert error.value.headers == {"Retry-After": "600"}
    now[0] += 599.1
    with pytest.raises(ApiError) as error:
        limiter.check("eli", "192.0.2.99")
    assert error.value.headers == {"Retry-After": "1"}
    now[0] += 0.9
    limiter.check("eli", "192.0.2.99")


def test_rolling_window_and_bounded_eviction(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: now[0])
    limiter = LoginRateLimiter(max_entries=4)
    limiter.record_failure("old", "old-ip")
    now[0] += 1
    limiter.record_failure("new", "new-ip")
    limiter.record_failure("newest", "newest-ip")
    assert len(limiter._failures) == 4
    assert ("username", "old") not in limiter._failures
    assert ("ip", "old-ip") not in limiter._failures
    now[0] += 600
    limiter.check("new", "new-ip")
    assert ("username", "new") not in limiter._failures
    assert ("ip", "new-ip") not in limiter._failures
    # Each failure expires independently rather than resetting a fixed window.
    limiter = LoginRateLimiter()
    for index in range(10):
        limiter.record_failure("eli", "ip")
        now[0] += 1
    now[0] += 590
    limiter.check("eli", "ip")
    limiter.record_failure("eli", "ip")
    with pytest.raises(ApiError):
        limiter.check("eli", "ip")


def test_http_limit_per_ip(client: TestClient, cheap_verification: None) -> None:
    for index in range(10):
        assert attempt(client, username=f"unknown-{index}").status_code == 401
    response = attempt(client, username="fresh-user")
    assert response.status_code == 429
    assert response.json()["code"] == "rate_limited"
    assert response.headers["Content-Type"] == "application/problem+json"
    assert 1 <= int(response.headers["Retry-After"]) <= 600


@pytest.mark.parametrize("client", [{"client": ("198.51.100.9", 4000)}], indirect=True)
def test_untrusted_forwarded_for_cannot_bypass_ip_limit(
    client: TestClient, cheap_verification: None
) -> None:
    client.app.state.settings.trusted_proxies = [ip_network("10.0.0.0/8")]
    for index in range(10):
        assert attempt(client, f"user-{index}", f"192.0.2.{index}").status_code == 401
    assert attempt(client, "fresh", "203.0.113.1").status_code == 429


@pytest.mark.parametrize("client", [{"client": ("10.0.0.5", 4000)}], indirect=True)
def test_trusted_proxy_separates_clients_and_still_limits_username(
    client: TestClient, cheap_verification: None
) -> None:
    client.app.state.settings.trusted_proxies = [ip_network("10.0.0.0/8")]
    for index in range(10):
        assert attempt(client, f"user-{index}", "192.0.2.1").status_code == 401
    assert attempt(client, "fresh", "192.0.2.1").status_code == 429
    assert attempt(client, "fresh", "192.0.2.2").status_code == 401
    client.app.state.login_rate_limiter = LoginRateLimiter()
    for index in range(10):
        assert attempt(client, "Eli", f"192.0.2.{index}").status_code == 401
    assert attempt(client, "ELI", "192.0.2.99").status_code == 429


@pytest.mark.parametrize("client", [{"client": ("10.0.0.5", 4000)}], indirect=True)
@pytest.mark.parametrize(
    "forwarded,expected",
    [
        (None, "10.0.0.5"),
        ("garbage", "10.0.0.5"),
        ("192.0.2.1, garbage", "10.0.0.5"),
        ("192.0.2.1, 10.0.0.6", "192.0.2.1"),
        ("192.0.2.99, 198.51.100.1", "198.51.100.1"),
        ("2001:db8::1", "2001:db8::1"),
    ],
)
def test_forwarded_chain(
    client: TestClient, cheap_verification: None, forwarded: str | None, expected: str
) -> None:
    client.app.state.settings.trusted_proxies = [ip_network("10.0.0.0/8")]
    assert attempt(client, ip=forwarded).status_code == 401
    assert ("ip", expected) in client.app.state.login_rate_limiter._failures


@pytest.mark.parametrize("client", [{"client": ("::1", 4000)}], indirect=True)
def test_default_does_not_trust_even_loopback(
    client: TestClient, cheap_verification: None
) -> None:
    assert client.app.state.settings.trusted_proxies == []
    attempt(client, ip="192.0.2.1")
    assert ("ip", "::1") in client.app.state.login_rate_limiter._failures


def test_parallel_login_failures_cannot_share_remaining_budget(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    verifying, release, second_checked = Event(), Event(), Event()

    def verify(*_):
        verifying.set()
        assert release.wait(timeout=5)
        return False

    monkeypatch.setattr("booksync.auth.login.verify_password", verify)
    limiter = LoginRateLimiter(limit=1)
    client.app.state.login_rate_limiter = limiter
    check = limiter.check

    def observe_check(username, ip):
        check(username, ip)
        if verifying.is_set():
            second_checked.set()

    monkeypatch.setattr(limiter, "check", observe_check)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(attempt, client)
        assert verifying.wait(timeout=5)
        second = pool.submit(attempt, client)
        try:
            # The first request is still verifying. A parallel request must wait
            # for its outcome instead of passing the same remaining budget.
            second_checked.wait(timeout=0.2)
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 401
        assert second.result(timeout=5).status_code == 429
