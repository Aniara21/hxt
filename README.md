# hxt

**Trade stock and commodity perpetuals on Hyperliquid from your terminal, with stops that are checked, not assumed, and a
guard that by default opens stock positions only in the regular US session.**

HIP-3 perpetuals trade around the clock. The stocks behind them trade up to 23 hours on weekdays, and not at weekends.
Outside the regular session (9:30 to 16:00 New York time) the oracle and the mark can drift apart, books thin out, and an
ordinary order goes through anyway. `hxt` checks first:

```
$ hxt order --config hxt.toml --coin xyz:NVDA --buy --size 1 --limit 136.2 --tp 140.2 --sl 133.4
Builder fee: 1 bp (0.01 % of notional) to 0x…
DRY RUN: nothing is sent to the exchange (mainnet, …)
xyz:NVDA: oracle 136.13, mark 136.21, session extended, held 0
REFUSED, nothing sent: xyz:NVDA: the session is extended; new exposure is allowed only in ['regular'] (reduce-only mode)
```

Allow extended hours in your config and the same order passes, with its take-profit and stop in the same action:

```
guard: allowed (mark gap 3.7 bp, limit gap 3.7 bp)
```

## Why use it

- **Session aware.** Pre-market, overnight, weekends, holidays and early closes, per market. You choose when new exposure
  is allowed; at any other time it only reduces.
- **Price guard.** Refuses an order when the mark is too far from the oracle, or your limit is too far from the market.
- **Stops that are checked.** It reads the venue back after sending, and says `UNPROTECTED` if a position has no live stop
  over all of it.
- **Your keys stay yours.** Runs on your machine with an agent key. It refuses your main wallet's key, and talks to nothing
  but the venue's API. No telemetry.
- **Dry run by default.** An order goes out only with `live = true` in the config *and* `--live` on the command line.
- **Script friendly.** One command per action, and an exit code for every outcome.

## Check it before you trust it

Fake trading bots that steal keys are common, and this is a new project from an account with no history. So don't take its
word for anything:

- **The key it uses.** An API wallet key, which can trade but cannot withdraw: [Hyperliquid's API page](https://app.hyperliquid.xyz/API)
  says so. `hxt` asks the venue whose key it was given, and refuses a main wallet's key or another account's. No tool should
  ever get your main wallet's key.
- **What it can sign.** Orders, cancels and leverage, on HIP-3 markets only. [`l1sign.py`](src/hxt/l1sign.py) refuses
  everything else, transfers and withdrawals included. You approve the fee in your own wallet.
- **Where it connects.** `api.hyperliquid.xyz`, or the test network's address. A network monitor will show you.
- **What it installs.** Three packages, pinned to exact versions in [`pyproject.toml`](pyproject.toml), and what they need.
- **What can still go wrong.** A stolen API wallet key can't withdraw, but it can lose your money in bad trades. Keep little in
  the account, give the key an expiry date, and remove it on the venue's API page when you stop.

The dry run below needs no key at all. Start there.

## Start

Python 3.11 or later, on macOS or Linux, from a clone of this repository. It is not on PyPI: a package there with this name
is not this tool.

```
pip install .
cp hxt.example.toml hxt.toml            # add your account address
hxt order --config hxt.toml --coin xyz:NVDA --buy --size 1 --limit 136.2 --tp 140.2 --sl 133.4
```

That is a dry run on live prices: it needs no key and sends nothing. Use a limit near the current price. Outside the
regular US session the order is refused, unless you add `"extended"` to `allowed_sessions` in the config.

When you want to trade, create an API wallet for your account on the venue's site and save its key:

```
mkdir -p ~/.hxt && (umask 077; cat > ~/.hxt/agent.key)   # paste the API wallet's key, then Enter and Ctrl-D
hxt approve-builder --config hxt.toml   # opens a local page: approve the fee with your own wallet
hxt check --config hxt.toml             # checks your agent key, the fee approval and the limits
```

Then set `live = true` and add `--live` to the command. To practise with play money, set `network = "testnet"` and delete
the `[builder]` table.

| Command | What it does |
|---|---|
| `hxt markets --config hxt.toml --dex xyz` | every market and its session right now |
| `hxt order` | a limit order with take-profit and stop |
| `hxt order --tif Alo --watch` | a resting order, protected as it fills while `hxt` runs |
| `hxt status` | your position, open orders, and whether a stop covers it |
| `hxt protect` | adds a stop to a position that lacks one |
| `hxt cancel` | protects what has filled, then cancels the rest |
| `hxt close` | closes the whole position now, with one order that can only reduce |
| `hxt approve-builder` | opens a page on your machine to approve the fee with your wallet |

All of them take `--config`. `touch ~/.hxt/STOP` blocks all new exposure until you delete the file; `hxt close` still works.

## Every position under a live stop

| Exit | Meaning |
|---|---|
| 0 | done; whatever is held has a stop over all of it. A dry run of `order` or `close` also ends 0: nothing was done |
| 2 | refused; nothing placed |
| 5 | `UNPROTECTED`: a position has no full stop. Act now |
| 6 | `UNKNOWN`: an answer was lost, or an order may still rest. Look at the venue |
| 7 | protected, but not finished: `--watch` ended early, or `close` could not sell or buy back all of it |

Every trading command is tested against a simulated venue that fails at each call in turn: lost answers, late fills, Ctrl-C.

## Fee

The builder fee in the example config pays this tool's author 1 bp (0.01 %) of each fill, on top of the venue's fees. It is
printed on every run and works only after you approve it, once, in your wallet. Delete the `[builder]` table to pay nothing; everything still works.

## Know before you trade

- Early software. On the test network an order has filled and its stop was placed and read back; no stop has been seen to
  fire there yet, and nothing has run on mainnet. Start small.
- These are leveraged derivatives. You can lose all your margin.
- A stop can fail to fill. If price jumps more than 3 % past it (`max_exit_band_bps`), you may stay in the position.
- `hxt` checks that a stop is there and covers your size. Whether its price makes sense is up to you.
- `--watch` protects only while it runs: a new fill usually waits about 5 seconds for its stop, longer if an answer is lost.
  Keep the computer awake. If `hxt` stopped, run `hxt status`.
- A market whose hours `hxt` does not know is reduce-only until you set them under `[sessions]`.
- Whether you may trade here depends on the venue's terms, the market deployer's terms and your local law. That is yours to
  check.

Questions and problems: open an issue, or write to [@hxtcli](https://x.com/hxtcli) on X.

Not affiliated with Hyperliquid or any market deployer. HYPERLIQUID is a trademark of Hyper Foundation. Not financial advice. [MIT licence](LICENSE), no warranty.
