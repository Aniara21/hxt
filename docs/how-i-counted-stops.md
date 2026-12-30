# How I counted: 535 accounts, 442 had a position with no stop order on the exchange

On Tuesday 22 December 2026 I read the public data of Hyperliquid accounts trading US stock perps (single stocks and ETFs, on the `xyz` markets). This is what I did and what it can't tell you.

I make [hxt](../README.md), a tool that sets stops on these markets. Its example config pays me 1 bp, and you can delete that. So I have an interest in this number.

## Who is in it

- I listed every account that traded one of those markets between 14:30 and 15:30 UTC, in regular US hours: 4,784.
- I read them in random order until 1,200 of them held a stock position. That took 1,683.
- 617 held at least $1,000 in one stock. I left out 82 that had ordinary orders on both sides of a market they held, because they look like market makers, who usually don't use stops. That leaves 535.

## What counts as a stop

- Any stop order on the closing side of the position, trailing stops included. Any size counts, even if it covers only part of the position.
- A stop attached to an order that had not filled yet also counted, though it protects nothing until then. Without those, the result is 443.
- An account is in the 442 if at least one of its positions of $1,000 or more had no stop order.

## Result

- 442 of 535, or 83% (95% interval: 79% to 86%).
- 424 of them had no stop on any of those positions.
- With the 82 I left out, it is 522 of 617, or 85%.
- Some market makers quote on one side only, and my rule misses them. Without every account that had an ordinary order waiting on a market it held (reduce-only orders aside), it is 388 of 473, or 82%.
- I also read a second group just before the US open that day: 3,000 accounts picked at random from regular users of third-party trading tools. Regular means on at least 10 of the 30 days to 11 December, with at least half of that trading on HIP-3 markets (stocks, but also commodities and others). 315 counted by the same rules, and 273 of them, or 87%, had a position with no stop order. 107 accounts were read in both groups.

## What I decided before looking

Before reading any account I wrote down the $1,000 rule, what counts as a stop, and when I would publish: only with at least 300 accounts counted, the low end of the 95% interval above half, and more than half in the second group too. If any of these had failed, the number would have stayed private.

During the reading, before computing any share, I added one condition: the low end above half also without the possible one-sided market makers. It could only make the rule stricter.

## What it doesn't say

- It isn't a count of unprotected people. A stop kept in someone's own program, or a hedge elsewhere, can't be seen from outside. Some people don't want a stop.
- These are accounts, not people. One person can have several.
- Accounts that trade a lot are more likely to be in it.
- The 535 come from one hour of one day, in regular US hours. They say nothing about nights or weekends. Each account was read once, up to two hours after I saw it trade.

## Checks

- Counting again with separate code first gave 443, because that code had missed trailing stops, the only stop of one account. With them it gives 442.
- Right after the reading I looked again at 40 accounts, picked at random, that had a position with no stop: 35 still had one, 5 had closed the position.

I'm not publishing addresses. To check your own account, use the small script on [this page](part-filled-stop.md). It needs no key. If something here is wrong, please open an issue.
