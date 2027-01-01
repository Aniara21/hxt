# Changes

## 0.1.6

- `hxt` is on PyPI: `pip install hxt`. GitHub uploads it from this repository, with no stored password or token. The code is the same
  as in 0.1.5.
- The README's install steps no longer need a clone. It also shows how to install the exact versions in `requirements.lock`.
- The stop check in `docs/` reads every group of markets, not only `xyz`, and says `UNKNOWN` if the position changes while it reads.

## 0.1.5

- An order that fills in part and does not rest no longer ends 6 with "may still rest and fill". The position had its stop; the
  warning was false. If the venue's answer is lost or contradicts itself, it still ends 6.
- The README was wrong about part fills: a default order keeps its attached take-profit and stop. They go when a resting order is
  cancelled after a part fill.
- New page: `docs/part-filled-stop.md`, on what happens to the attached stop after a part fill, with a small read-only script that
  looks for a stop of the whole position. It needs no key and does not need `hxt`.

## 0.1.4

- `UNPROTECTED` now names a stop with a fixed size when there is one, and says why it is not counted.
- A dry run says that `hxt` also sends a stop of the whole position if the order fills.
- The fee line says which orders carry the fee and which do not. It used to say every order did, which was wrong.
- Removed code that could sign two actions the tool never sends: a timed cancel of all orders, and a change of leverage. Also
  removed the message that approves an agent key. `hxt` can now sign orders and cancels, and prepare the fee approval.
- Client order ids no longer contain a counter. Orders sent by `hxt` may still be recognisable in other ways.
- `hxt --version`.
- A dry run of `hxt order` refuses an order against the side you hold. It used to allow some that a live run refuses.
- A mistyped dex name is a refusal (exit 2) that says what to type. It used to end 6, as if an answer had been lost.
- The help is right about `--sl`, `hxt cancel` and what `hxt approve-builder` sends.
- `requirements.lock`: every package at an exact version, with its hash, the build and test tools included.

## 0.1.3

- Asks the venue whose key it was given before anything is signed, and refuses a main wallet's key or another account's.
- A damaged nonce file is a refusal, not a crash.

## 0.1.2

- `hxt close`: closes the whole position with one order that can only reduce. Checked against a wrong mark price, a position
  that shrinks before the send, and a fee approval that cannot be read.

## 0.1.1

- Fixed: 0.1.0 sent its stop with a fixed size. Such a stop does not follow the position if it grows, and `hxt` then reported
  its own stop as missing: a filled order ended `UNPROTECTED`, and `--watch` did not start. The stop now covers the whole
  position.
- Fixed: a stop still waiting on an unfilled order was counted as cover.

## 0.1.0

- First public version.
