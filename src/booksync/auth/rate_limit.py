import math
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Iterator
from contextlib import contextmanager
from ipaddress import ip_address

from fastapi import Request

from booksync.errors import ApiError


class LoginRateLimiter:
    """Per-process rolling failure windows; bounded keys and timestamps per key."""

    def __init__(
        self, *, max_entries: int = 10_000, limit: int = 10, window: int = 600
    ) -> None:
        self.max_entries = max_entries
        self.limit = limit
        self.window = window
        self._failures: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()
        self._lock = threading.RLock()

    @contextmanager
    def attempt(self, username: str, ip: str) -> Iterator[None]:
        # Serialize password checks and failure accounting in this small, single
        # process service. Parallel requests cannot spend the same failure budget.
        with self._lock:
            self.check(username, ip)
            yield

    def _keys(self, username: str, ip: str) -> tuple[tuple[str, str], tuple[str, str]]:
        return ("username", username.casefold()), ("ip", ip)

    def _prune(self, key: tuple[str, str], now: float) -> deque[float]:
        failures = self._failures.get(key, deque())
        while failures and failures[0] <= now - self.window:
            failures.popleft()
        if not failures:
            self._failures.pop(key, None)
        return failures

    def check(self, username: str, ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            retries = [
                self.window - (now - failures[0])
                for key in self._keys(username, ip)
                if len(failures := self._prune(key, now)) >= self.limit
            ]
        if retries:
            raise ApiError(
                429,
                "rate_limited",
                "Too many requests",
                "Too many failed login attempts. Try again later.",
                headers={"Retry-After": str(max(1, math.ceil(max(retries))))},
            )

    def record_failure(self, username: str, ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            for key in self._keys(username, ip):
                failures = self._prune(key, now)
                failures.append(now)
                # Concurrent failures cannot make any individual window unbounded.
                while len(failures) > self.limit:
                    failures.popleft()
                self._failures[key] = failures
                self._failures.move_to_end(key)
            while len(self._failures) > self.max_entries:
                self._failures.popitem(last=False)


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    trusted = request.app.state.settings.trusted_proxies
    try:
        address = ip_address(peer)
        if not any(address in network for network in trusted):
            return str(address)
        forwarded = request.headers.get("X-Forwarded-For")
        if not forwarded:
            return str(address)
        chain = [ip_address(part.strip()) for part in forwarded.split(",")]
    except ValueError:
        return peer
    # Walk right-to-left so an untrusted client cannot spoof the leftmost entry.
    for previous in reversed(chain):
        if not any(address in network for network in trusted):
            break
        address = previous
    return str(address)
