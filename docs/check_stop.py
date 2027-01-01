#!/usr/bin/env python3
"""Which stops cover each position of a Hyperliquid account? Read-only: public data, no key, standard library only.

    python3 check_stop.py ACCOUNT_ADDRESS [--dex xyz]

It reads the main perps and every HIP-3 group (xyz, io, para and so on). Use --dex to read one group only, --dex "" for
the main perps only. Use your main account's address, not the API wallet's. A sub-account has its own address: check
each one separately.
Exit code: 0 every position has a stop on the whole position (or there are no positions), 1 at least one has not,
2 no answer you can rely on: it could not be read, changed while reading, or the address is not an account.
"""

import argparse
import http.client
import json
import sys
import urllib.request
from decimal import Decimal

URL = "https://api.hyperliquid.xyz/info"


def info(body):
    request = urllib.request.Request(URL, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=20) as answer:
        return json.load(answer)


def positions(user, dex):
    state = info({"type": "clearinghouseState", "user": user, "dex": dex})
    held = {p["position"]["coin"]: Decimal(p["position"]["szi"]) for p in state["assetPositions"]}
    return {coin: size for coin, size in held.items() if size}


def stops(coin, size, orders):
    """(stops on the whole position as (order id, trigger price), total size of the fixed-size stops)."""
    # A stop attached to an order that still waits protects nothing yet: the order lists it under "children".
    waiting = {child["oid"] for o in orders for child in o.get("children") or []}
    closing = "A" if size > 0 else "B"  # A sells, B buys
    whole, fixed = [], Decimal(0)
    for o in orders:
        if o["coin"] != coin or o["side"] != closing or not o["isTrigger"] or not o["reduceOnly"]:
            continue
        if "stop" not in o["orderType"].lower() or o["oid"] in waiting:
            continue
        if str(o.get("triggerCondition")).lower() == "triggered":  # it has fired already
            continue
        if o["isPositionTpsl"] and Decimal(o["origSz"]) == 0:  # size 0 means: whatever the position is by then
            whole.append((o["oid"], str(o["triggerPx"])))
        else:
            fixed += Decimal(o["sz"])
    return whole, fixed


def every_group():
    """The names of all groups of perp markets. The main perps come first, as "" (the exchange lists them as null)."""
    listed = info({"type": "perpDexs"})
    if not isinstance(listed, list) or len(listed) < 2 or listed[0] is not None:
        raise ValueError("the list of market groups is not in the form this script knows")
    return [""] + [group["name"] for group in listed[1:]]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("account")
    parser.add_argument("--dex")
    args = parser.parse_args()
    try:
        role = info({"type": "userRole", "user": args.account})["role"]
        if role == "agent":
            print("UNKNOWN: this is an API wallet's address. Use the address of the main account it trades for.")
            return 2
        if role == "missing":
            print("UNKNOWN: Hyperliquid has no account at this address. Use your main account's address.")
            return 2
        groups = every_group() if args.dex is None else [args.dex]
        subs = info({"type": "subAccounts", "user": args.account}) or []
        held = {dex: positions(args.account, dex) for dex in groups}
        found = []
        for dex in groups:
            if held[dex]:
                orders = info({"type": "frontendOpenOrders", "user": args.account, "dex": dex})
                found += [(coin, size, *stops(coin, size, orders)) for coin, size in held[dex].items()]
        # Every group is read again at the end, the empty ones too: a position may have opened in one already read.
        if {dex: positions(args.account, dex) for dex in groups} != held:
            print("UNKNOWN: a position changed while reading. Run it again.")
            return 2
    except (OSError, http.client.HTTPException, ValueError, LookupError, TypeError, AttributeError,
            ArithmeticError) as error:
        print(f"UNKNOWN: could not read the exchange's answer ({type(error).__name__}: {error})")
        return 2
    if not found:
        where = f"any of the {len(groups)} groups of perp markets" if args.dex is None else args.dex or "the main perps"
        print(f"no open positions on {where} at this address")
    missing = False
    for coin, size, whole, fixed in found:
        if whole:
            print(f"{coin} {size}: stop on the whole position, trigger price " + ", ".join(px for _, px in whole))
            continue
        missing = True
        if fixed:
            print(f"{coin} {size}: only fixed-size stops, {fixed} in total. They don't grow with the position")
        else:
            print(f"{coin} {size}: NO STOP on the exchange")
    if subs:
        print(f"note: this account has sub-accounts ({len(subs)}), not read here. Check each one by its own address")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
