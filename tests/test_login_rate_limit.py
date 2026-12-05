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
        ("2001:db8::1", "2001:db8::/64"),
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
    assert ("ip", "::/64") in client.app.state.login_rate_limiter._failures


def test_parallel_login_failures_cannot_share_remaining_budget(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    verifying, release = Event(), Event()

    def verify(*_):
        verifying.set()
        assert release.wait(timeout=5)
        return False

    monkeypatch.setattr("booksync.auth.login.verify_password", verify)
    client.app.state.login_rate_limiter = LoginRateLimiter(limit=1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(attempt, client)
        try:
            assert verifying.wait(timeout=5)
            # The pending attempt spends the budget immediately. The 429 must
            # arrive while the first password verification is still blocked.
            second = pool.submit(attempt, client)
            assert second.result(timeout=2).status_code == 429
            assert not first.done()
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 401


@pytest.mark.parametrize("client", [{"client": ("10.0.0.5", 4000)}], indirect=True)
def test_repeated_forwarded_headers_use_proxy_appended_line(
    client: TestClient, cheap_verification: None
) -> None:
    client.app.state.settings.trusted_proxies = [ip_network("10.0.0.0/8")]
    data = {
        "username": "unknown",
        "password": "incorrect",
        "device": {"name": "Phone", "platform": "ios"},
    }
    response = client.post(
        "/v1/auth/login",
        json=data,
        headers=[
            ("X-Forwarded-For", "192.0.2.99"),
            ("X-Forwarded-For", "198.51.100.1, 10.0.0.6"),
        ],
    )
    assert response.status_code == 401
    failures = client.app.state.login_rate_limiter._failures
    assert ("ip", "198.51.100.1") in failures
    assert ("ip", "192.0.2.99") not in failures


def test_ipv6_clients_share_subnet_budget() -> None:
    limiter = LoginRateLimiter(limit=2)
    limiter.record_failure("one", "2001:db8:1:2::1")
    limiter.record_failure("two", "2001:0db8:0001:0002::ffff")
    with pytest.raises(ApiError) as error:
        limiter.check("three", "2001:db8:1:2:abcd::1234")
    assert error.value.status == 429
    limiter.check("three", "2001:db8:1:3::1")


def test_ipv4_mapped_ipv6_uses_ipv4_budget() -> None:
    limiter = LoginRateLimiter(limit=2)
    limiter.record_failure("one", "::ffff:192.0.2.1")
    limiter.record_failure("two", "192.0.2.1")
    for address in ("192.0.2.1", "::ffff:c000:201"):
        with pytest.raises(ApiError) as error:
            limiter.check("three", address)
        assert error.value.status == 429
    # Separate IPv4 clients must not share the IPv6 ::/64 budget.
    limiter.check("three", "::ffff:192.0.2.2")
    limiter.check("three", "::1")


@pytest.mark.parametrize("outcome", ["success", "failure", "exception"])
def test_pending_attempts_release_budget(outcome: str) -> None:
    limiter = LoginRateLimiter(limit=1)
    try:
        with limiter.attempt("ELI", "192.0.2.1") as reservation:
            with pytest.raises(ApiError):
                limiter.check("eli", "192.0.2.2")
            with pytest.raises(ApiError):
                limiter.check("other", "192.0.2.1")
            if outcome == "failure":
                reservation.failed = True
            elif outcome == "exception":
                raise RuntimeError("database unavailable")
    except RuntimeError:
        assert outcome == "exception"
    assert not limiter._pending
    if outcome == "failure":
        with pytest.raises(ApiError):
            limiter.check("eli", "192.0.2.1")
    else:
        limiter.check("eli", "192.0.2.1")


@pytest.mark.parametrize("client", [{"client": ("10.0.0.5", 4000)}], indirect=True)
def test_unrelated_logins_verify_concurrently_and_capacity_rejects_promptly(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    client.app.state.settings.trusted_proxies = [ip_network("10.0.0.0/8")]
    client.app.state.login_rate_limiter = LoginRateLimiter(max_verifications=2)
    both_verifying, release, lock = Event(), Event(), Lock()
    active, peak = 0, 0

    def verify(*_):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 2:
                both_verifying.set()
        try:
            assert release.wait(timeout=5)
            return False
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr("booksync.auth.login.verify_password", verify)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(attempt, client, "one", "192.0.2.1")
        second = pool.submit(attempt, client, "two", "192.0.2.2")
        try:
            assert both_verifying.wait(timeout=3)
            third = pool.submit(attempt, client, "three", "192.0.2.3")
            response = third.result(timeout=2)
            assert response.status_code == 429
            assert response.headers["Retry-After"] == "1"
            assert not first.done() and not second.done()
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 401
        assert second.result(timeout=5).status_code == 401
    assert peak == 2
    # Both semaphore slots and the rejected request's reservation are released.
    assert attempt(client, "three", "192.0.2.3").status_code == 401
    assert not client.app.state.login_rate_limiter._pending
