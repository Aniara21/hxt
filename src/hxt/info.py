"""Read-only `POST /info` client: request weights, pacing under a per-minute weight budget, and a stop at the first 429.

`/info` needs no key and changes nothing. The venue limits each IP to 1,200 weight a minute; `l2Book`, `allMids`,
`clearinghouseState` and `orderStatus` weigh 2 and every other info request 20 (rate-limits page). The client
spends at most `budget_per_minute` (default 600, half the venue's limit, so other tools on the same IP keep room),
sleeping when a request would exceed it, in any closed 60-second window. Exchange actions (orders, cancels) are not
counted here: the venue limits them separately, by address. A 429 is a stop: the client refuses every later request until a person
builds a new one. It sends a generic client name and nothing else that identifies its user.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from hxt import __version__

MAINNET_INFO = "https://api.hyperliquid.xyz/info"
TESTNET_INFO = "https://api.hyperliquid-testnet.xyz/info"
VENUE_LIMIT_PER_MINUTE = 1200
LIGHT = frozenset({"l2Book", "allMids", "clearinghouseState", "orderStatus"})
USER_AGENT = f"hxt/{__version__}"


class InfoStop(RuntimeError):
    """A rate limit, a refusal or a transport failure on `/info`. The client is spent."""


def weight(request: dict[str, Any]) -> int:
    t = request.get("type")
    if not isinstance(t, str):
        raise ValueError(f"an info request needs a type: {request!r}")
    return 2 if t in LIGHT else 20


@dataclass
class InfoClient:
    url: str = MAINNET_INFO
    budget_per_minute: int = 600
    timeout_s: float = 10.0
    transport: httpx.BaseTransport | None = None
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    _spent: deque[tuple[float, int]] = field(default_factory=deque)
    _stopped: str | None = None
    _client: httpx.Client | None = None

    def __post_init__(self) -> None:
        if self.url not in (MAINNET_INFO, TESTNET_INFO):
            raise ValueError(f"info URL must be the venue's own: {self.url!r}")
        if not (0 < self.budget_per_minute <= VENUE_LIMIT_PER_MINUTE):
            raise ValueError(f"budget must be in 1..{VENUE_LIMIT_PER_MINUTE} weight a minute")

    @property
    def stopped(self) -> str | None:
        return self._stopped

    def spent_last_minute(self) -> int:
        """Weight stamped in the closed window [now - 60 s, now]: a stamp exactly 60 s old still counts."""
        now = self.clock()
        while self._spent and self._spent[0][0] < now - 60.0:
            self._spent.popleft()
        return sum(w for _, w in self._spent)

    def _pace(self, w: int) -> None:
        if w > self.budget_per_minute:
            raise InfoStop(f"one request weighs {w}, more than the budget of {self.budget_per_minute}")
        while self.spent_last_minute() + w > self.budget_per_minute:
            oldest = self._spent[0][0]
            self.sleep(max(oldest + 60.0 - self.clock(), 0.05))

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                transport=self.transport,
                timeout=self.timeout_s,
                headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
                follow_redirects=False,
            )
        return self._client

    def post(self, request: dict[str, Any]) -> Any:
        if self._stopped is not None:
            raise InfoStop(f"stopped earlier: {self._stopped}")
        w = weight(request)
        self._pace(w)
        self._spent.append((self.clock(), w))
        try:
            r = self._http().post(self.url, json=request)
        except httpx.HTTPError as exc:
            self._stopped = f"transport error on {request['type']}: {type(exc).__name__}"
            raise InfoStop(self._stopped) from exc
        if r.status_code == 429:
            self._stopped = "the venue answered 429 (rate limited); wait, then start again by hand"
            raise InfoStop(self._stopped)
        if r.status_code != 200:
            self._stopped = f"the venue answered HTTP {r.status_code} on {request['type']}"
            raise InfoStop(self._stopped)
        try:
            return r.json()
        except ValueError as exc:
            self._stopped = f"{request['type']}: the answer is not JSON (a challenge page?)"
            raise InfoStop(self._stopped) from exc

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
