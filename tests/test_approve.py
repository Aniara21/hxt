"""The fee approval page: served on loopback only, it asks the user's own wallet to sign one message this tool built,
and the tool posts it only when the signature is the configured account's."""

from __future__ import annotations

import http.client
import json
import re
import socket
import threading

import httpx
import pytest
from tests.conftest import FIXTURES, SDK_TEST_KEY, sign_typed
from tests.test_cli import BUILDER, REGULAR, write_config

from hxt import approve, cli, send
from hxt import exchange as ex
from hxt import usersign as u
from hxt._eth import Account
from hxt.orders import Builder
from hxt.wire import SignRefused

ME = Account.from_key(SDK_TEST_KEY).address.lower()
OTHER_KEY = "0x" + "11" * 32
NONCE = 1_797_346_800_000


def signed(typed, key=SDK_TEST_KEY):
    """What `eth_signTypedData_v4` answers: 65 bytes in hex, r then s then v."""
    s = sign_typed(key, typed)
    return "0x" + f"{int(s['r'], 16):064x}{int(s['s'], 16):064x}{s['v']:02x}"


class Venue:
    """The two endpoints as the approval sees them: what is approved, and an answer to give."""

    def __init__(self, *, approved=0, answer=None, applies=True, status=200):
        self.approved, self.applies, self.status = approved, applies, status
        self.answer = answer or {"status": "ok", "response": {"type": "default"}}
        self.posts = []

    def info(self, request):
        assert json.loads(request.content) == {"type": "maxBuilderFee", "user": ME, "builder": BUILDER}
        return httpx.Response(200, json=self.approved)

    def exchange(self, request):
        self.posts.append((str(request.url), json.loads(request.content)))
        if self.applies:
            self.approved = 10
        return httpx.Response(self.status, json=self.answer)


class Browser:
    """A page and a wallet, over a real loopback socket."""

    def __init__(self, url):
        self.host, self.port, self.path = re.fullmatch(
            r"http://(127\.0\.0\.1):(\d+)(/[\w-]{20,}/)", url
        ).groups()

    def call(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection(self.host, int(self.port), timeout=10)
        c.sock = socket.socket()
        c.sock.connect((self.host, int(self.port)))
        h = {"Origin": f"http://{self.host}:{self.port}", "Content-Type": "application/json"}
        c.request(method, path, None if body is None else json.dumps(body), {**h, **(headers or {})})
        r = c.getresponse()
        text = r.read().decode()
        c.close()
        return r, text

    def post(self, what, body, **kw):
        r, text = self.call("POST", self.path + what, body, **kw)
        return r.status, json.loads(text) if text else {}

    def approve(self, key=SDK_TEST_KEY, chain="0xa4b1", account=ME):
        status, typed = self.post("message", {"account": account, "chainId": chain})
        assert status == 200, typed
        return typed, self.post(
            "approval", {"nonce": typed["message"]["nonce"], "signature": signed(typed, key)}
        )


def run(tmp_path, venue, drive, *args, account=ME, network="mainnet", wait_s=20.0):
    cfg = write_config(tmp_path)
    cfg.write_text(cfg.read_text().replace("0x" + "3" * 40, account).replace('"mainnet"', f'"{network}"'))
    lines, errors, threads = [], [], []

    def open_browser(url):
        def go():
            try:
                drive(Browser(url))
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=go)
        threads.append(t)
        t.start()

    deps = cli.Deps(
        out=lines.append, now=lambda: REGULAR, info_transport=httpx.MockTransport(venue.info),
        exchange_transport=httpx.MockTransport(venue.exchange), sleep=lambda s: None,
        open_browser=open_browser, approval_wait_s=wait_s,
    )  # fmt: skip
    code = cli.main(["approve-builder", "--config", str(cfg), *args], deps)
    for t in threads:
        t.join(20)
    if errors:
        raise errors[0]
    return code, lines


def test_an_approval_signed_by_the_account_is_posted_once_and_read_back(tmp_path):
    venue, seen = Venue(), {}

    def drive(b):
        seen["typed"], seen["answer"] = b.approve()

    code, lines = run(tmp_path, venue, drive)
    assert code == 0 and lines[0].startswith("Builder fee: 1 bp") and "approved" in lines[-1]
    status, body = seen["answer"]
    assert status == 200 and body["outcome"] == "approved"
    ((url, payload),) = venue.posts
    assert url == "https://api.hyperliquid.xyz/exchange"
    action = payload["action"]
    assert action == {
        "maxFeeRate": "0.01%", "builder": BUILDER, "nonce": payload["nonce"], "type": "approveBuilderFee",
        "signatureChainId": "0xa4b1", "hyperliquidChain": "Mainnet",
    }  # fmt: skip
    assert payload["nonce"] == int(REGULAR.timestamp() * 1000)
    assert u.recover(u.typed_data(u.APPROVE_BUILDER_FEE, action), payload["signature"]).lower() == ME


def test_the_wallet_is_asked_for_only_the_fields_the_type_hashes(tmp_path):
    seen = {}

    def drive(b):
        seen["typed"], _ = b.approve(chain="0x1")

    run(tmp_path, Venue(), drive, network="testnet")
    typed = seen["typed"]
    assert list(typed["message"]) == ["hyperliquidChain", "maxFeeRate", "builder", "nonce"]
    assert typed["domain"]["chainId"] == 1 and typed["message"]["hyperliquidChain"] == "Testnet"


def test_testnet_goes_to_the_testnet(tmp_path):
    venue = Venue()
    run(tmp_path, venue, lambda b: b.approve(), network="testnet")
    assert [url for url, _ in venue.posts] == ["https://api.hyperliquid-testnet.xyz/exchange"]


def test_a_signature_from_another_wallet_is_not_posted_and_can_be_tried_again(tmp_path):
    venue, seen = Venue(), []

    def drive(b):
        seen.append(b.approve(key=OTHER_KEY)[1][1])
        assert venue.posts == []
        seen.append(b.approve()[1][1])

    code, _ = run(tmp_path, venue, drive)
    assert code == 0 and [s["outcome"] for s in seen] == ["refused", "approved"] and len(venue.posts) == 1


def test_a_signature_without_a_message_or_used_twice_is_not_posted(tmp_path):
    venue = Venue(answer={"status": "err", "response": "no"}, applies=False)
    seen = []

    def drive(b):
        seen.append(b.post("approval", {"signature": "0x" + "1" * 130}))
        typed, first = b.approve()
        seen.append(first)
        seen.append(b.post("approval", {"nonce": typed["message"]["nonce"], "signature": signed(typed)}))

    code, _ = run(tmp_path, venue, drive, wait_s=2.0)
    assert code == cli.REFUSED_EXIT and len(venue.posts) == 1
    assert [s[1]["outcome"] for s in seen] == ["refused"] * 3


@pytest.mark.parametrize("sig", ["", "0x", "0x" + "1" * 128, "0x" + "g" * 130, 7, None, "0x" + "0" * 130])
def test_a_malformed_signature_is_refused(tmp_path, sig):
    venue, seen = Venue(), []

    def drive(b):
        _, typed = b.post("message", {"account": ME, "chainId": "0x1"})
        seen.append(b.post("approval", {"nonce": typed["message"]["nonce"], "signature": sig}))

    code, _ = run(tmp_path, venue, drive, wait_s=1.0)
    assert code == cli.REFUSED_EXIT and seen[0][1]["outcome"] == "refused" and venue.posts == []


def test_the_venues_refusal_is_shown_in_its_own_words(tmp_path):
    says = "Builder has insufficient balance to be approved"
    seen = []
    code, lines = run(
        tmp_path, Venue(answer={"status": "err", "response": says}, applies=False),
        lambda b: seen.append(b.approve()[1][1]), wait_s=1.0,
    )  # fmt: skip
    assert code == cli.REFUSED_EXIT and says in seen[0]["text"] and any(says in x for x in lines)


@pytest.mark.parametrize("applies", [True, False])
def test_an_unreadable_answer_is_settled_by_the_read_back(tmp_path, applies):
    seen = []
    code, _ = run(
        tmp_path, Venue(status=502, applies=applies), lambda b: seen.append(b.approve()[1][1]), wait_s=1.0
    )
    assert (code, seen[0]["outcome"]) == ((0, "approved") if applies else (6, "unknown"))


def test_accepted_but_not_shown_is_not_called_approved(tmp_path):
    seen = []
    code, lines = run(tmp_path, Venue(applies=False), lambda b: seen.append(b.approve()[1][1]), wait_s=1.0)
    assert code == 6 and seen[0]["outcome"] == "unknown" and "hxt check" in lines[-1]


def test_an_account_already_approved_opens_nothing(tmp_path):
    def drive(b):
        raise AssertionError("no page should open")

    code, lines = run(tmp_path, Venue(approved=10), drive)
    assert code == 0 and "nothing to do" in lines[-1]


def test_nobody_signing_ends_with_nothing_sent(tmp_path):
    venue = Venue()
    code, lines = run(tmp_path, venue, lambda b: None, wait_s=0.2)
    assert code == cli.REFUSED_EXIT and venue.posts == [] and "nothing was sent" in lines[-1]


@pytest.mark.parametrize(
    "body",
    [
        {"account": BUILDER, "chainId": "0x1"},  # not the configured account
        {"account": ME, "chainId": 1},
        {"account": ME, "chainId": "0x0"},
        {"account": ME, "chainId": "0x" + "f" * 40},
        {"account": ME},
        [],
    ],
)
def test_no_message_is_built_for_another_account_or_a_bad_chain(tmp_path, body):
    seen = []
    run(tmp_path, Venue(), lambda b: seen.append(b.post("message", body)), wait_s=1.0)
    assert seen[0][0] == 400 and "message" not in seen[0][1]


def test_other_origins_hosts_paths_and_bodies_get_nothing(tmp_path):
    venue, seen = Venue(), []
    ok = {"account": ME, "chainId": "0x1"}

    def drive(b):
        def status(*a, **k):
            seen.append(b.call(*a, **k)[0].status)

        status("POST", b.path + "message", ok, headers={"Origin": "https://example.com"})
        status("POST", b.path + "message", ok, headers={"Host": f"example.com:{b.port}"})
        status("GET", b.path, headers={"Host": f"localhost.example.com:{b.port}"})
        status("POST", b.path + "message", ok, headers={"Content-Type": "text/plain"})
        status("POST", "/message", ok)
        status("GET", "/")
        status("GET", b.path[:-2] + "/")
        status("POST", b.path + "message", {"account": ME, "chainId": "0x1", "pad": "x" * 20_000})
        status("PUT", b.path, ok)

    run(tmp_path, venue, drive, wait_s=1.0)
    assert all(400 <= s < 600 for s in seen) and len(seen) == 9 and venue.posts == []


def test_a_post_without_an_origin_is_refused(tmp_path):
    seen = []
    run(
        tmp_path, Venue(),
        lambda b: seen.append(b.call("POST", b.path + "message", {"account": ME, "chainId": "0x1"}, {"Origin": ""})[0].status),
        wait_s=1.0,
    )  # fmt: skip
    assert seen == [403]


def test_the_page_states_the_deal_and_loads_nothing_from_outside(tmp_path):
    seen = []
    run(tmp_path, Venue(), lambda b: seen.append(b.call("GET", b.path)), wait_s=1.0)
    r, page = seen[0]
    assert r.status == 200 and r.getheader("Content-Type") == "text/html; charset=utf-8"
    for fact in (BUILDER, ME, "0.01%", "mainnet"):
        assert fact in page
    assert "tool's author" not in page  # a user may have named another builder
    assert not re.search(r"(?:src|href)\s*=|https?://|innerHTML|eval\(", page)
    csp = r.getheader("Content-Security-Policy")
    assert "default-src 'none'" in csp and "connect-src 'self'" in csp and "unsafe" not in csp
    assert "frame-ancestors 'none'" in csp
    assert r.getheader("Referrer-Policy") == "no-referrer" and r.getheader("Cache-Control") == "no-store"


def test_print_prepares_and_never_opens_or_sends(tmp_path):
    def drive(b):
        raise AssertionError("no page should open")

    venue = Venue()
    code, lines = run(tmp_path, venue, drive, "--print")
    typed = json.loads(next(x for x in lines if x.startswith("typed data: "))[12:])
    assert code == 0 and venue.posts == [] and typed["message"]["maxFeeRate"] == "0.01%"


def test_no_browser_only_prints_the_address(tmp_path):
    def drive(b):
        raise AssertionError("no page should open")

    code, lines = run(tmp_path, Venue(), drive, "--no-browser", wait_s=0.2)
    assert code == cli.REFUSED_EXIT and any("http://127.0.0.1:" in x for x in lines)


def test_ctrl_c_while_waiting_says_what_was_sent(tmp_path):
    def interrupt(url):
        raise KeyboardInterrupt

    lines = []
    cfg = write_config(tmp_path)
    cfg.write_text(cfg.read_text().replace("0x" + "3" * 40, ME))
    venue = Venue()
    deps = cli.Deps(
        out=lines.append, now=lambda: REGULAR, info_transport=httpx.MockTransport(venue.info),
        exchange_transport=httpx.MockTransport(venue.exchange), open_browser=interrupt,
    )  # fmt: skip
    assert cli.main(["approve-builder", "--config", str(cfg)], deps) == cli.REFUSED_EXIT
    assert "nothing was sent" in lines[-1]


def _typed():
    message = u.approve_builder_fee_message(BUILDER, 10, NONCE, is_mainnet=True)
    return u.typed_data(u.APPROVE_BUILDER_FEE, message)


def _agent_approval():
    """The SDK's own `ApproveAgent` typed data and signature, by the account of these tests."""
    vectors = json.loads((FIXTURES / "sdk_generated_8d8e554f.json").read_text())["vectors"]
    v = next(v for v in vectors if v["name"] == "approve_agent_named")["by_network"]["mainnet"]
    return v["typed_data"], v["signature"]


def test_the_poster_sends_nothing_but_a_builder_approval():
    posts = []
    transport = httpx.MockTransport(lambda r: posts.append(r) or httpx.Response(200, json={}))
    agent, signature = _agent_approval()
    with pytest.raises(SignRefused, match="builder"):
        send.post_builder_approval(agent, signature, ME, mainnet=True, transport=transport)
    typed = _typed()
    with pytest.raises(SignRefused, match="Mainnet"):  # a mainnet approval never goes to the test network
        send.post_builder_approval(
            typed, sign_typed(SDK_TEST_KEY, typed), ME, mainnet=False, transport=transport
        )
    assert posts == []


@pytest.mark.parametrize(
    "answer", [{}, [], "ok", {"status": "ok"}, {"status": "ok", "response": {"type": "order"}}]
)
def test_an_answer_of_another_shape_is_unknown(answer):
    typed = _typed()
    with pytest.raises(ex.TransportUnknown):
        send.post_builder_approval(
            typed, sign_typed(SDK_TEST_KEY, typed), ME, mainnet=True,
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=answer)),
        )  # fmt: skip


@pytest.mark.parametrize("chain", ["0x0", "1", "0xA4B1", "0x01", 1, None, "0x" + "f" * 17])
def test_the_signing_chain_is_a_plain_hex_chain_id(chain):
    with pytest.raises(SignRefused, match="chain"):
        u.approve_builder_fee_message(BUILDER, 10, NONCE, is_mainnet=True, signature_chain_id=chain)


def test_a_wallet_that_answers_v_as_0_or_1_is_understood(tmp_path):
    venue, seen = Venue(), []

    def drive(b):
        _, typed = b.post("message", {"account": ME, "chainId": "0x1"})
        sig = signed(typed)
        seen.append(
            b.post(
                "approval",
                {"nonce": typed["message"]["nonce"], "signature": f"{sig[:-2]}{int(sig[-2:], 16) - 27:02x}"},
            )[1]
        )

    assert run(tmp_path, venue, drive, wait_s=2.0)[0] == 0 and seen[0]["outcome"] == "approved"
    assert venue.posts[0][1]["signature"]["v"] in (27, 28)


def test_each_message_has_its_own_nonce_even_on_a_still_clock(tmp_path):
    seen = []

    def drive(b):
        for _ in range(3):
            seen.append(b.post("message", {"account": ME, "chainId": "0x1"})[1]["message"]["nonce"])

    run(tmp_path, Venue(), drive, wait_s=1.0)
    assert len(set(seen)) == 3 and seen == sorted(seen)


@pytest.mark.parametrize("kind", ["approved", "unknown", None])
def test_a_signature_after_the_end_is_not_submitted(kind):
    """`kind` is how the page ended: settled by an earlier signature, or (None) by the time limit."""
    submitted = []

    def submit(typed, signature):
        submitted.append(typed)
        return approve.Outcome(kind, "x")

    page = approve.ApprovalPage(
        account=ME, builder=Builder(BUILDER, 10), mainnet=True, now_ms=lambda: NONCE, submit=submit
    )
    typed = page.message({"account": ME, "chainId": "0x1"})
    nonce, late = typed["message"]["nonce"], signed(typed)
    if kind is None:
        assert page.wait(lambda: None, 0.01) is None
    else:
        assert page.approval({"nonce": nonce, "signature": late}).kind == kind
        typed = page.message({"account": ME, "chainId": "0x1"})
        nonce, late = typed["message"]["nonce"], signed(typed)
        page._server.server_close()
    before = len(submitted)
    assert (
        page.approval({"nonce": nonce, "signature": late}).kind == approve.REFUSED
        and len(submitted) == before
    )


def test_a_signature_for_an_older_message_does_not_use_up_the_current_one(tmp_path):
    """Two tabs: the first one's signature arrives after the second asked for its own message."""
    venue, seen = Venue(), []

    def drive(b):
        ask = {"account": ME, "chainId": "0x1"}
        old, new = b.post("message", ask)[1], b.post("message", ask)[1]
        for typed in (old, new):
            body = {"nonce": typed["message"]["nonce"], "signature": signed(typed)}
            seen.append(b.post("approval", body)[1]["outcome"])

    assert run(tmp_path, venue, drive, wait_s=2.0)[0] == 0
    assert seen == ["refused", "approved"] and len(venue.posts) == 1


class _Interrupted:
    """The page's lock as the waiting thread sees it when Ctrl-C lands while a signed approval holds it."""

    def __init__(self, lock, times):
        self.lock, self.times = lock, times

    def __enter__(self):
        if self.times and threading.current_thread() is threading.main_thread():
            self.times -= 1
            raise KeyboardInterrupt
        return self.lock.__enter__()

    def __exit__(self, *exc):
        return self.lock.__exit__(*exc)

    def acquire(self, blocking=True):
        return self.lock.acquire(blocking=blocking)

    def release(self):
        self.lock.release()


@pytest.mark.parametrize(("ctrl_c", "kind"), [(1, "approved"), (2, "unknown")])
def test_ctrl_c_while_an_approval_is_handled_never_says_nothing_was_sent(ctrl_c, kind):
    started, finish = threading.Event(), threading.Event()

    def submit(typed, signature):
        started.set()
        finish.wait(5)
        return approve.Outcome("approved", "x")

    page = approve.ApprovalPage(
        account=ME, builder=Builder(BUILDER, 10), mainnet=True, now_ms=lambda: NONCE, submit=submit
    )
    typed = page.message({"account": ME, "chainId": "0x1"})
    body = {"nonce": typed["message"]["nonce"], "signature": signed(typed)}
    worker = threading.Thread(target=page.approval, args=(body,))

    def opened():
        worker.start()
        assert started.wait(5)
        page._lock = _Interrupted(page._lock, ctrl_c)
        page._posting = False  # the signature is taken, the post has not begun: still not "nothing"
        threading.Timer(0.3, finish.set).start()

    outcome = page.wait(opened, 0.01)
    worker.join(5)
    assert outcome is not None and outcome.kind == kind


def test_a_connection_that_never_opened_is_not_called_sent(tmp_path):
    class Refusing(Venue):
        def exchange(self, request):
            raise httpx.ConnectError("refused")

    seen = []
    code, lines = run(tmp_path, Refusing(), lambda b: seen.append(b.approve()[1][1]), wait_s=1.0)
    assert code == 6 and "was sent" not in seen[0]["text"] + lines[-1] and "hxt check" in lines[-1]


@pytest.mark.parametrize("port", ["80", "1023", "65536", "-1", "x"])
def test_a_port_a_browser_names_differently_or_that_cannot_be_is_refused(tmp_path, port):
    with pytest.raises(SystemExit) as stop:
        cli.main(["approve-builder", "--config", str(write_config(tmp_path)), "--port", port])
    assert stop.value.code == 2
