# hxt

**Does your stock perp position on Hyperliquid have a stop that grows with it? Check with one file. No key, nothing to install
except Python 3.**

[Read the file](https://github.com/Aniara21/hxt/blob/main/docs/check_stop.py) first. It sends your account address to `api.hyperliquid.xyz`, reads public data, and can't place
an order.

```
curl -O https://raw.githubusercontent.com/Aniara21/hxt/main/docs/check_stop.py
python3 check_stop.py YOUR_ACCOUNT_ADDRESS
```

What it prints, on example data:

![The two commands above, then three lines. xyz:NVDA 2: stop on the whole position, trigger price 133.4. xyz:TSLA 5: only fixed-size stops, 3 in total. They don't grow with the position. xyz:AAPL -4: NO STOP on the exchange.](https://raw.githubusercontent.com/Aniara21/hxt/main/docs/check_stop.gif)

`hxt` itself is the order tool: it sends an order with its stop and take-profit, then reads your position back. The example config
pays me, the author, 1 bp (0.01 %). Delete its `[builder]` table to pay me nothing; everything still works.

## The order tool

**Trade stock and commodity perpetuals on Hyperliquid from your terminal, with stops that are checked, not assumed, and a
guard that by default opens single stocks only in the regular US session.**

HIP-3 perpetuals trade around the clock; the stocks behind them don't. Outside the regular session (9:30 to 16:00 New York time)
the oracle and the mark can drift apart, books thin out, and an ordinary order goes through anyway. `hxt` checks first:

```
$ hxt order --config hxt.toml --coin xyz:NVDA --buy --size 1 --limit 136.2 --tp 140.2 --sl 133.4
Builder fee: 1 bp (0.01 % of notional) to 0x…, on entries, …
DRY RUN: nothing is sent to the exchange (mainnet, …)
xyz:NVDA: oracle 136.13, mark 136.21, session extended, held 0
REFUSED, nothing sent: xyz:NVDA: the session is extended; new exposure is allowed only in ['regular'] (reduce-only mode)
```

Allow extended hours in your config and the same order passes, with its take-profit and stop in the same action:

```
guard: allowed (mark gap 5.9 bp, limit gap 5.1 bp)
```

And this is `hxt status` on a position whose stop doesn't follow it (simulated venue from `tests/`, first lines left out):

```
position 2 (entry 350)
  open: Stop Market sell 2, reduce-only, oid 1001, no client id
UNPROTECTED: position 2 has no live stop of the whole position
  not counted: the stop of a fixed size 2, oid 1001: it does not follow the position
```

## Why use it

- **Session aware.** Pre-market, overnight, weekends, holidays and early closes, per market. You choose when new exposure
  is allowed; at any other time you can only close. Stock index and commodity markets follow futures hours: by default they can be
  opened from Sunday evening to Friday, nights included.
- **Price guard.** Refuses to open when the mark, or your limit, is too far from the oracle.
- **Stops that are checked.** It reads the venue back after sending, and says `UNPROTECTED` if a position has no live
  whole-position stop, the kind that grows with it.
- **Dry run by default.** An order goes out only with `live = true` in the config *and* `--live` on the command line.

## Check it before you trust it

Fake trading bots that steal keys are common, and this is a new project from an account with no history. So check:

- **Who makes this.** One developer, under a pseudonym. Nobody independent has audited this code. The project's accounts are this
  one and [@hxtcli](https://x.com/hxtcli) on X. I will never ask for your keys, your seed phrase or money in a message.
- **The key it uses.** An API wallet key, which can trade but cannot withdraw, as [Hyperliquid's API
  page](https://app.hyperliquid.xyz/API) says. `hxt` asks the venue whose key it was given, and refuses a main wallet's key or
  another account's. If the venue doesn't answer, `hxt` opens nothing, but still sends a stop, a cancel or a close. No tool should
  ever get your main wallet's key.
- **What it can sign.** Orders and cancels, on HIP-3 markets only. [`l1sign.py`](https://github.com/Aniara21/hxt/blob/main/src/hxt/l1sign.py) refuses everything else,
  transfers and withdrawals included. You approve the fee in your own wallet.
- **Where it connects.** Only `api.hyperliquid.xyz`, or the test network's address. No telemetry. A network monitor will show you.
- **What it installs.** Three pinned packages, which bring others. [`requirements.lock`](https://github.com/Aniara21/hxt/blob/main/requirements.lock)
  lists every one with its exact version and hash, and the tools to build and test `hxt`. [Start](https://github.com/Aniara21/hxt#start) shows how
  to install those.
- **What can still go wrong.** A stolen API wallet key can lose your money in bad trades. Keep little in the account, give the key
  an expiry date, and remove it when you stop.

## Start

You need Python 3.11 or later, on macOS or Linux. Run `python3 --version` first: on a Mac it can say 3.9 even when a newer one is
installed. If so, write `python3.11` (or the newer one you have) instead of `python3` in the first line. With an older
Python, pip stops at `No matching distribution found for hxt`: delete the `hxt-env` folder and start again with the newer one.

```
python3 -m venv hxt-env && . hxt-env/bin/activate
pip install hxt
curl -o hxt.toml https://raw.githubusercontent.com/Aniara21/hxt/v0.1.6/hxt.example.toml
```

The last line downloads the example config. [`hxt` on PyPI](https://pypi.org/project/hxt/) is uploaded from this repository by GitHub,
under the PyPI account `hxtcli`. A package with a similar name is not this tool.

`hxt` pins three packages, and pip picks the versions of the smaller ones below them. To get exactly the versions in
`requirements.lock`, each checked by its hash, use these two lines instead of `pip install hxt`:

```
pip install --require-hashes -r https://raw.githubusercontent.com/Aniara21/hxt/v0.1.6/requirements.lock
pip install --no-deps hxt==0.1.6
```

Put your account address in `hxt.toml`, in lowercase. Then look around:

```
hxt status --config hxt.toml --coin xyz:NVDA
hxt order --config hxt.toml --coin xyz:NVDA --buy --size 1 --limit 136.2 --tp 140.2 --sl 133.4
```

`status` shows your position in that market, its orders, and whether it has a whole-position stop. The order is a dry run on live
prices. Neither needs a key or places an order. The market and prices are only an example: NVDA has probably moved since, and then
`hxt order` refuses and prints the oracle and mark price. Put `--limit` within 1 % of the oracle. To allow orders outside the
regular US session, add `"extended"` to `allowed_sessions` in the config.

When you want to trade, create an API wallet for your account on the venue's site. Save its key with this command: run it on its
own, paste the key, then press Enter and Ctrl-D.

```
mkdir -p ~/.hxt && (umask 077; cat > ~/.hxt/agent.key)
```

Next, approve the fee with your own wallet, on a local page that opens. Then check the key, the approval and the limits:

```
hxt approve-builder --config hxt.toml
hxt check --config hxt.toml
```

Then set `live = true` and add `--live` to the command. To practise with play money, set `network = "testnet"` and delete
the `[builder]` table.

| Command | What it does |
|---|---|
| `hxt markets --config hxt.toml --dex xyz` | every market and its session right now |
| `hxt order` | a limit order with take-profit and stop; what doesn't fill at once is cancelled |
| `hxt order --tif Alo --watch` | a resting order, protected as it fills while `hxt` runs |
| `hxt status` | your position, open orders, and whether it has a whole-position stop |
| `hxt protect` | adds a stop to a position that lacks one |
| `hxt cancel` | with `--sl`, puts a stop on what has filled; then cancels the rest |
| `hxt close` | closes the whole position now, with one order that can only reduce |
| `hxt approve-builder` | approves the fee with your own wallet |

`hxt peg` is experimental and refused without `--experimental`. Its stop has a fixed size, so `hxt status` then says `UNPROTECTED`.
It has two more exit codes: 3, partly filled and under a stop; 4, closed again because its stop failed.

All of them take `--config`. While the file `~/.hxt/STOP` exists, `hxt` sends nothing that could open or add to a position; `hxt close`
still works. An order already waiting at the venue can still fill: cancel it.

## What the exit codes tell you

| Exit | Meaning |
|---|---|
| 0 | done; whatever is held has a stop over all of it. A dry run of `order` or `close` also ends 0: nothing was done |
| 2 | refused, or nothing matched at your limit. If part of an order filled first, the last lines show it and its stop |
| 5 | `UNPROTECTED`: a position has no whole-position stop. Look at it now |
| 6 | `UNKNOWN` or `STOPPED`: an answer was lost, the venue could not be read, or an order may still rest. Look at the venue |
| 7 | protected, but not finished: `--watch` stopped after a stop was refused or not confirmed, or `close` left part of the position |

Every trading command is tested against a simulated venue that fails at each call in turn: lost answers, late fills, Ctrl-C.

## Fee

The builder fee in the example config pays this tool's author 1 bp (0.01 %), on top of the venue's fees. It works only after you
approve it, once, in your wallet. `hxt` can't approve it for you: that takes your main wallet's signature, and `hxt` refuses that
wallet's key. Delete the `[builder]` table to pay the author nothing; everything still works.

- **What carries it.** Entries, the take-profit and stop attached to them, `hxt close` once the fee is approved, and every order of
  `hxt peg`. The whole-position stop and take-profit that `hxt` adds carry no fee.
- **What you sign.** One message, `ApproveBuilderFee`. Reject it if the type, the highest rate (0.01 %) or the builder address in your
  config differs. It goes to the venue even with `live = false`; `hxt approve-builder --print` shows it without sending.
- **What others see.** Trades here are public by account address, with or without the fee. With the fee on, the venue also publishes
  each fill that carries it under this builder's address, with your account address and the closed profit.

## Stop using it

1. **Orders still waiting.** Cancel them on the venue's site, or with `hxt cancel --live` and the id that `hxt order` printed; add
   `--sl` if part has filled. Leave the stop of a position you still hold.
2. **Positions.** `hxt close --config hxt.toml --coin xyz:NVDA --live` closes one market, if `live = true` in the config. Check on
   the venue's site that no position is left.
3. **The key.** On the venue's [API page](https://app.hyperliquid.xyz/API), press Remove beside the API wallet. From then on its key
   can't trade for you. Don't use the same key again: make a new one.
4. **The fee.** The approval you signed stays on your account until you withdraw it, and `hxt` can't do that for you yet. It only sets
   a maximum: without your key nobody can charge it.
5. **Your machine.** Last, because `hxt close` needs the key in it: delete `~/.hxt`, your `hxt.toml` and the `hxt-env` folder.

## Know before you trade

- Early software. The author has made one small real trade on mainnet, with an earlier version and the builder fee off. The order
  filled, a stop over the whole position was read back from the venue, and `hxt close` closed it. No stop has been seen to fire
  yet. Start small.
- These are leveraged derivatives. You can lose all your margin. `hxt` does not set or show leverage or the liquidation price: an
  order uses the leverage set on your account for that market. Check it on the venue's site first.
- A stop can fail to fill. If price jumps more than 3 % past it (`max_exit_band_bps`), you may stay in the position.
- After a full fill you may see two stops and two take-profits: the pair attached to the order, with a fixed size, and the pair
  `hxt` adds for the whole position. If the order fills only in part (the default kind, which doesn't rest), both pairs stay too,
  and the attached one keeps the order's full size. If a resting order is cancelled after a part fill, its attached pair goes with
  it and the pair `hxt` added stays. All of them can only reduce.
  [More on this, with a check that needs no key](https://github.com/Aniara21/hxt/blob/main/docs/part-filled-stop.md).
- `hxt` counts only a stop set on the whole position, the kind that follows its size. A stop with a fixed size shows as
  `UNPROTECTED`, even if it matches your position today.
- `hxt` checks that a stop covers your size, not that its price makes sense.
- `--watch` protects only while it runs: a new fill usually waits about 5 seconds for its stop, longer if an answer is lost.
  Keep the computer awake. If `hxt` stopped, run `hxt status`.
- A market whose hours `hxt` does not know is reduce-only until you set them under `[sessions]`.
- Commit times here are set to midnight UTC on purpose. For real dates, use the releases.
- Check that the venue's terms, the market deployer's terms and your local law let you trade here.

Questions and problems: open an issue, or write to [@hxtcli](https://x.com/hxtcli) on X. Issues are public: remove your account address
and order ids first.

Not affiliated with Hyperliquid or any market deployer. HYPERLIQUID is a trademark of Hyper Foundation. Not financial advice. [MIT licence](https://github.com/Aniara21/hxt/blob/main/LICENSE), no warranty.
