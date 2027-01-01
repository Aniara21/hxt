# Your order filled only in part. Is there still a stop?

On Hyperliquid you can attach a take-profit and a stop to an order. If the order fills only in part, whether they stay depends on how it ended.

| How the order ended after a part fill | The attached stop | How I know |
|---|---|---|
| You cancelled the rest of a resting order | **is cancelled too** | [their TP/SL page](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/take-profit-and-stop-loss-orders-tp-sl); all 3 cases I found |
| The exchange cancelled the rest for lack of margin | is placed | the same page |
| It was an IOC: the rest was dropped at once | stayed, all 86 times | public order histories, 10 accounts; the page doesn't name this case |

The IOC count is small. Most of those orders were at least 90% filled, and in 83 of the 86 the stop was one on the whole position. I haven't tried it with an order of my own. So don't rely on the table: look.

## Look

[`check_stop.py`](check_stop.py) is one file. It needs no key and nothing installed except Python 3. Read it first. Then download it and run it:

```
curl -O https://raw.githubusercontent.com/Aniara21/hxt/main/docs/check_stop.py
python3 check_stop.py YOUR_ACCOUNT_ADDRESS
```

It sends your address to `api.hyperliquid.xyz` and nowhere else, and it can't place an order.

It prints one line for each position, on the main perps and on every HIP-3 group (`xyz`, `io`, `para` and so on). The first version read only the `xyz` markets: if you have that one, download it again.

```
xyz:NVDA 2: stop on the whole position, trigger price 133.4
xyz:TSLA 5: only fixed-size stops, 3 in total. They don't grow with the position
xyz:AAPL -4: NO STOP on the exchange
```

It ends with exit code 0 if every position has a stop on the whole position, 1 if one doesn't, and 2 if it couldn't tell. So your own script can call it after an order.

It doesn't check that the stop's price makes sense: look at the trigger price it prints. A trailing stop counts as a fixed-size one. A stop with a limit price counts as a stop, though it may not fill if the price jumps. Use your main account's address, not the API wallet's. A sub-account has its own address: check each one separately.

If you write the check yourself, four things are easy to miss:

- Ask `frontendOpenOrders`, with the `dex`. `openOrders` doesn't say which orders are stops.
- Without a `dex`, positions and open orders cover the main perps only. A stock perp is left out, with no error. So ask once for each group you trade.
- A stop attached to an order that is still waiting protects nothing yet. It is listed under that order's `children`.
- A stop on the whole position has `isPositionTpsl` true and size `0.0`. Zero doesn't mean it is empty: it means whatever you hold when it fires.

## Add one that follows the position

With the official Python SDK, once something has filled:

```python
exchange.bulk_orders(
    [{
        "coin": "xyz:NVDA",
        "is_buy": False,           # the closing side: False for a long, True for a short
        "sz": 0,                   # 0 means the whole position, whatever it is when the stop fires
        "limit_px": 129.4,         # the worst price you accept
        "order_type": {"trigger": {"triggerPx": 133.4, "isMarket": True, "tpsl": "sl"}},
        "reduce_only": True,
    }],
    grouping="positionTpsl",
)
```

For `xyz` markets, create the `Exchange` with `perp_dexs=["xyz"]`. I compared the order this builds with the one my own tool sends, and they have the same form, but I haven't sent it through the SDK. Try it on the test network first, then run the check again.

A stop can still fail to fill if the price jumps past your limit.

## Who wrote this

I make [hxt](../README.md), a command line tool that does this check after every order. Its example config pays me 1 bp, and you can delete that. Nothing on this page needs it. If something here is wrong, please open an issue.
