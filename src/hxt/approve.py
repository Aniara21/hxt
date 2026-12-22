"""The fee approval page: a page on this machine where the user's own wallet signs the builder-fee approval.

`ApproveBuilderFee` must be signed by the account's main wallet, whose key this tool never holds. So the tool serves
one page on 127.0.0.1, the page asks the wallet in the user's browser to sign one message, and the tool posts it.

What keeps it narrow:
- the server listens on the loopback address only, under a random path, and answers nothing whose `Host` or (for a
  POST) `Origin` is not its own, so another site open in the same browser can neither read it nor drive it;
- the page loads nothing from anywhere and talks to this server only (its Content-Security-Policy says so);
- the message is built here, from the configuration, and kept here: the page sends back a signature, never a
  message. The signature must recover to the configured account over exactly that message (`usersign.check_signed`)
  before anything is posted, and each message is used once (its nonce comes back with the signature);
- the wallet signs on whatever chain it is on (`signatureChainId` is "the id of the chain used when signing"), so
  nothing asks it to switch networks or to send a transaction.
"""

from __future__ import annotations

import html
import json
import re
import secrets
import socketserver
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from hxt import usersign
from hxt._eth import to_hex
from hxt.orders import Builder
from hxt.wire import SignRefused

HOST = "127.0.0.1"
MAX_BODY = 4096
APPROVED, REFUSED, UNKNOWN = "approved", "refused", "unknown"
_SIGNATURE = re.compile(r"0x[0-9a-fA-F]{130}")


@dataclass(frozen=True)
class Outcome:
    kind: str  # APPROVED, REFUSED (nothing changed: it can be tried again) or UNKNOWN
    text: str


def split_signature(value: Any) -> dict[str, Any]:
    """A wallet's 65-byte hex signature as the venue takes it: r, s and v apart."""
    if not isinstance(value, str) or not _SIGNATURE.fullmatch(value):
        raise SignRefused(
            "the wallet's answer is not a 65-byte signature (a smart-contract wallet cannot approve this way)"
        )
    v = int(value[130:], 16)
    return {
        "r": to_hex(int(value[2:66], 16)),
        "s": to_hex(int(value[66:130], 16)),
        "v": v + 27 if v < 2 else v,
    }


def wallet_view(typed: Mapping[str, Any]) -> dict[str, Any]:
    """The typed data with only the message fields its type hashes: the digest is the same, and the wallet shows
    nothing it does not sign."""
    message = typed["message"]
    return {
        **typed,
        "message": {f["name"]: message[f["name"]] for f in typed["types"][typed["primaryType"]]},
    }


class ApprovalPage:
    """One approval, from the page's address to its outcome. `submit` posts a signed approval and says how it went."""

    def __init__(
        self,
        *,
        account: str,
        builder: Builder,
        mainnet: bool,
        now_ms: Callable[[], int],
        submit: Callable[[Mapping[str, Any], Mapping[str, Any]], Outcome],
        port: int = 0,
    ) -> None:
        self.account, self.builder, self.mainnet = account, builder, mainnet
        self._now_ms, self._submit = now_ms, submit
        self._lock = threading.Lock()  # one request at a time reads or changes what follows
        self._pending: dict[str, Any] | None = None
        self._nonce = 0
        self._closed = False
        self.last: Outcome | None = None
        self._done = threading.Event()
        self._path = f"/{secrets.token_urlsafe(24)}/"
        self._server = _Server((HOST, port), _handler(self))
        self._origin = f"http://{HOST}:{self._server.server_address[1]}"
        self.url = self._origin + self._path

    def wait(self, opened: Callable[[], None], timeout_s: float) -> Outcome | None:
        """Serve until an approval is settled, the time runs out or Ctrl-C. None: no signed approval was handled."""
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        ).start()
        try:
            try:
                opened()
                self._done.wait(timeout_s)
            except KeyboardInterrupt:
                pass
            for _ in range(
                2
            ):  # an approval being handled is seen through; it takes a second Ctrl-C to leave it
                try:
                    with self._lock:
                        self._closed = True  # none starts after this
                        return self.last
                except KeyboardInterrupt:
                    continue
            self._closed = True
            if self._lock.acquire(blocking=False):
                self._lock.release()
                return self.last
            return Outcome(UNKNOWN, "interrupted while an approval was being handled: run hxt check")
        finally:
            self._server.shutdown()
            self._server.server_close()

    # --- what the page may ask ----------------------------------------------------------------------------------

    def message(self, body: Any) -> dict[str, Any]:
        """The typed data for the wallet to sign. Raises SignRefused for another account or an odd chain id."""
        if not isinstance(body, dict) or body.get("account") != self.account:
            raise SignRefused(f"the configuration's account is {self.account}: select it in your wallet")
        with self._lock:
            self._nonce = max(self._nonce + 1, self._now_ms())
            message = usersign.approve_builder_fee_message(
                self.builder.address,
                self.builder.fee_tenths_bp,
                self._nonce,
                is_mainnet=self.mainnet,
                signature_chain_id=body.get("chainId"),
            )
            self._pending = usersign.typed_data(usersign.APPROVE_BUILDER_FEE, message)
            return wallet_view(self._pending)

    def approval(self, body: Any) -> Outcome:
        with self._lock:
            typed = self._pending
            if self._closed or (self.last is not None and self.last.kind != REFUSED):
                return Outcome(REFUSED, "this page has ended: run hxt approve-builder again")
            if typed is None or not isinstance(body, dict) or body.get("nonce") != typed["message"]["nonce"]:
                return Outcome(
                    REFUSED, "that message is no longer the one to sign (another tab?): start again"
                )
            self._pending = None
            try:
                signature = split_signature(body.get("signature"))
                self.last = self._submit(typed, signature)
            except SignRefused as exc:
                self.last = Outcome(REFUSED, f"nothing was sent: {exc}")
            return self.last

    def settle(self) -> None:
        if self.last is not None and self.last.kind != REFUSED:
            self._done.set()

    def page(self, nonce: str) -> str:
        bps = self.builder.fee_tenths_bp / 10
        facts = {
            "NONCE": nonce,
            "ACCOUNT": self.account,
            "BUILDER": self.builder.address,
            "RATE": usersign.max_fee_rate(self.builder.fee_tenths_bp),
            "PER10K": f"{bps:.2f}",
            "NETWORK": "mainnet" if self.mainnet else "testnet",
        }
        return re.sub(r"\{\{(\w+)\}\}", lambda m: html.escape(facts[m[1]], quote=True), PAGE)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(
            self
        )  # HTTPServer's own looks the host's name up; nothing here needs it
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # a tab closed half-way; the terminal says how the approval itself ended


def _handler(page: ApprovalPage) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # an idle connection a browser opens ahead of time is dropped
        server_version, sys_version = "hxt", ""

        def log_message(self, format: str, *args: Any) -> None:
            pass  # the path is the page's secret: it is not logged

        def _reply(self, status: int, body: str, kind: str = "application/json", csp: str = "") -> None:
            raw = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", csp or "default-src 'none'")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(raw)

        def _error(self, status: int, text: str) -> None:
            self._reply(status, json.dumps({"error": text}))

        def _ours(self) -> bool:
            return f"http://{self.headers.get('Host')}" == page._origin

        def do_GET(self) -> None:
            if not self._ours() or not secrets.compare_digest(self.path.encode(), page._path.encode()):
                return self._error(404, "not found")
            nonce = secrets.token_urlsafe(16)
            csp = (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; "
                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            )
            self._reply(200, page.page(nonce), "text/html", csp)

        def do_POST(self) -> None:
            if not self._ours() or self.headers.get("Origin") != page._origin:
                return self._error(403, "not this page")
            head, _, what = self.path.rpartition("/")
            if not secrets.compare_digest(f"{head}/".encode(), page._path.encode()):
                return self._error(404, "not found")
            if self.headers.get("Content-Type") != "application/json":
                return self._error(415, "JSON only")
            length = self.headers.get("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,6}", length) or int(length) > MAX_BODY:
                return self._error(413, "too large")
            try:
                body = json.loads(self.rfile.read(int(length)))
            except ValueError:
                return self._error(400, "not JSON")
            if what == "message":
                try:
                    return self._reply(200, json.dumps(page.message(body)))
                except SignRefused as exc:
                    return self._error(400, str(exc))
            if what == "approval":
                outcome = page.approval(body)
                try:
                    return self._reply(200, json.dumps({"outcome": outcome.kind, "text": outcome.text}))
                finally:
                    page.settle()
            return self._error(404, "not found")

    return Handler


PAGE = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Approve the builder fee</title>
<style nonce="{{NONCE}}">
:root { color-scheme: light dark; --ink: #16211d; --soft: #5b6964; --line: #d5ddd9; --bg: #f6f8f7; --go: #0b6b4f; --on: #fff; --bad: #a4262c; }
@media (prefers-color-scheme: dark) { :root { --ink: #e8efec; --soft: #9aaba4; --line: #2f3b37; --bg: #101614; --go: #57d3a8; --on: #06251b; --bad: #ff9a94; } }
* { box-sizing: border-box; }
body { margin: 0; padding: 48px 20px; background: var(--bg); color: var(--ink); font: 16px/1.5 system-ui, sans-serif; }
main { max-width: 560px; margin: 0 auto; }
h1 { font-size: 28px; line-height: 1.2; margin: 0 0 8px; text-wrap: balance; }
p { margin: 0 0 16px; }
dl { margin: 24px 0; border-top: 1px solid var(--line); }
dl div { padding: 12px 0; border-bottom: 1px solid var(--line); }
dt { color: var(--soft); font-size: 14px; }
dd { margin: 0; overflow-wrap: anywhere; }
code { font: 14px/1.5 ui-monospace, Menlo, Consolas, monospace; }
#wallets { display: grid; gap: 8px; margin: 24px 0 16px; }
button { min-height: 48px; padding: 0 20px; border: 0; border-radius: 6px; background: var(--go); color: var(--on); font: 600 16px system-ui, sans-serif; cursor: pointer; }
button:disabled { opacity: .5; cursor: default; }
button:focus-visible { outline: 3px solid var(--ink); outline-offset: 2px; }
#status { min-height: 3em; }
#status.bad { color: var(--bad); }
#status.good { color: var(--go); font-weight: 600; }
.soft { color: var(--soft); font-size: 14px; }
</style>
<body data-account="{{ACCOUNT}}">
<main>
<h1>Approve the builder fee</h1>
<p>Sign once with your own wallet. After that, orders sent with hxt can carry this fee.</p>
<dl>
<div><dt>Highest fee you allow</dt><dd>{{RATE}} of each fill: {{PER10K}} USD per 10,000 USD traded, on top of the venue's own fees</dd></div>
<div><dt>Paid to</dt><dd><code>{{BUILDER}}</code></dd></div>
<div><dt>Your account</dt><dd><code>{{ACCOUNT}}</code></dd></div>
<div><dt>Network</dt><dd>Hyperliquid {{NETWORK}}</dd></div>
</dl>
<div id="wallets"></div>
<p id="status" role="status">Looking for a wallet in this browser.</p>
<p class="soft">This signature moves no funds and cannot place orders. This page runs on your computer; hxt checks the signature, then sends it to the venue.</p>
</main>
<script nonce="{{NONCE}}">
"use strict";
const account = document.body.dataset.account;
const box = document.getElementById("wallets");
const line = document.getElementById("status");
const seen = new Set();
let ended = false;

function say(text, tone) { line.textContent = text; line.className = tone || ""; }
function lock(on) { for (const b of box.children) b.disabled = on; }

async function ask(what, body) {
  let r;
  try {
    r = await fetch(what, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  } catch (e) {
    throw new Error("hxt is no longer running. Start hxt approve-builder again.");
  }
  const answer = await r.json();
  if (!r.ok) throw new Error(answer.error);
  return answer;
}

async function approve(wallet) {
  lock(true);
  let sent = false;
  try {
    say("Connect the account shown above in your wallet.");
    const listed = await wallet.request({ method: "eth_requestAccounts" });
    if (!Array.isArray(listed)) throw new Error("The wallet did not say which account is connected. Try again.");
    const accounts = listed.map((a) => String(a).toLowerCase());
    if (!accounts.includes(account)) throw new Error("Your wallet is connected with another account. Select the account shown above, then try again.");
    const chain = await wallet.request({ method: "eth_chainId" });
    if (!/^(0x[0-9a-f]+|[0-9]+)$/i.test(String(chain))) throw new Error("The wallet did not say which network it is on. Try again.");
    const chainId = "0x" + BigInt(chain).toString(16);
    const typed = await ask("message", { account, chainId });
    say("Check the message in your wallet, then sign it.");
    const signature = await wallet.request({ method: "eth_signTypedData_v4", params: [account, JSON.stringify(typed)] });
    say("Sending the approval.");
    sent = true;
    const result = await ask("approval", { nonce: typed.message.nonce, signature });
    if (result.outcome === "approved") { ended = true; say("Approved. You can close this page and go back to the terminal.", "good"); return; }
    if (result.outcome === "unknown") { ended = true; say("Not confirmed: " + result.text, "bad"); return; }
    say("Not approved: " + result.text, "bad");
  } catch (e) {
    if (sent) { ended = true; say("The answer from hxt was lost. Look at the terminal for the result.", "bad"); }
    else if (e && e.code === 4001) say("You declined in the wallet. Nothing was sent.", "bad");
    else say((e && e.message) || "The wallet did not answer. Try again.", "bad");
  } finally {
    lock(ended);
  }
}

function add(name, wallet) {
  if (seen.has(wallet)) return;
  seen.add(wallet);
  const b = document.createElement("button");
  b.textContent = "Approve with " + String(name).slice(0, 40);
  b.addEventListener("click", () => approve(wallet));
  box.append(b);
  if (seen.size === 1) say("Select your wallet to start.");
}

window.addEventListener("eip6963:announceProvider", (e) => add(e.detail.info.name, e.detail.provider));
window.dispatchEvent(new Event("eip6963:requestProvider"));
setTimeout(() => {
  if (!seen.size && window.ethereum) add("your browser wallet", window.ethereum);
  if (!seen.size) say("No wallet found in this browser. Open the address shown in the terminal in the browser that has your wallet extension.", "bad");
}, 600);
</script>
</body>
</html>
"""
