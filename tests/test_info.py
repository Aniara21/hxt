"""info.py over a mock transport: weights, pacing, the stop at the first 429, and a closed URL."""

from __future__ import annotations

import httpx
import pytest

from hxt import info
from hxt.info import InfoClient, InfoStop


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s


def _client(handler, budget=600):
    clock = Clock()
    c = InfoClient(
        budget_per_minute=budget, transport=httpx.MockTransport(handler), clock=clock, sleep=clock.sleep
    )
    return c, clock


def test_weights():
    assert info.weight({"type": "l2Book", "coin": "xyz:A"}) == 2
    assert info.weight({"type": "orderStatus"}) == 2
    assert info.weight({"type": "metaAndAssetCtxs", "dex": "xyz"}) == 20
    with pytest.raises(ValueError):
        info.weight({})


def test_posts_json_with_a_generic_client_name_only():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"ok": 1})

    c, _ = _client(handler)
    assert c.post({"type": "perpDexs"}) == {"ok": 1}
    (req,) = seen
    assert req.method == "POST" and str(req.url) == info.MAINNET_INFO
    assert req.headers["user-agent"] == info.USER_AGENT
    assert "cookie" not in req.headers and "authorization" not in req.headers


def test_paces_under_the_budget():
    c, clock = _client(lambda r: httpx.Response(200, json=[]), budget=60)
    for _ in range(3):
        c.post({"type": "perpDexs"})  # 20 each: the third fills the minute
    assert clock.slept == []
    c.post({"type": "perpDexs"})
    assert clock.slept and sum(clock.slept) >= 59.9
    assert c.spent_last_minute() <= 60


def test_a_429_stops_every_later_request():
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(429)

    c, _ = _client(handler)
    with pytest.raises(InfoStop, match="429"):
        c.post({"type": "perpDexs"})
    with pytest.raises(InfoStop, match="stopped earlier"):
        c.post({"type": "perpDexs"})
    assert len(calls) == 1


@pytest.mark.parametrize(
    "response",
    [httpx.Response(403, text="no"), httpx.Response(200, text="<html>challenge</html>"), httpx.Response(302)],
)
def test_refusals_and_challenge_pages_stop(response):
    c, _ = _client(lambda r: response)
    with pytest.raises(InfoStop):
        c.post({"type": "perpDexs"})
    assert c.stopped


def test_transport_error_stops():
    def handler(req):
        raise httpx.ConnectError("down")

    c, _ = _client(handler)
    with pytest.raises(InfoStop, match="transport"):
        c.post({"type": "perpDexs"})


def test_only_the_venue_url_and_a_sane_budget():
    with pytest.raises(ValueError):
        InfoClient(url="https://example.invalid/info")
    for b in (0, 1201):
        with pytest.raises(ValueError):
            InfoClient(budget_per_minute=b)
    c, _ = _client(lambda r: httpx.Response(200, json=[]), budget=10)
    with pytest.raises(InfoStop, match="more than the budget"):
        c.post({"type": "perpDexs"})
