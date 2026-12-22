"""A kill switch outside the process: while a file exists at the configured path, every action that could add
exposure is refused. It is checked before each action, so `touch` on that path stops a running tool between two
orders, from another terminal or another program, without signalling it.

What passes a set switch: cancels, and a **position bracket**: an order action grouped `positionTpsl` whose every
order is a reduce-only take-profit or stop-loss trigger. Such an action can only close a position that already
exists, so refusing it would leave a fill without its stop exactly when the user has asked for less risk. What does
not pass: any entry, any IOC, and the configured flatten (a market-crossing order the user did not send by hand).
`hxt close` is sent by hand: its switch is built with `closing`, which also passes reduce-only orders.

What a set switch leaves behind: positions stay open, under whatever brackets they have or receive; the venue keeps
running the resting TP/SL triggers; an entry still resting at the venue stays there until it is cancelled (the
pegged entry cancels its own when it sees the switch). The tool never closes a position because the switch is set.

A check that cannot tell whether the file exists (a permission error, a vanished directory) counts as present:
the switch fails closed. Removing the file is the user's step; the tool never removes it.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: The only action types that may pass a set switch: they take risk off and add none.
ALLOWED_WHEN_SET = frozenset({"cancel", "cancelByCloid"})


def is_position_bracket(action: Any) -> bool:
    """A `positionTpsl` order action of reduce-only TP/SL triggers only: it can close a position, never open one."""
    if not (
        isinstance(action, Mapping)
        and action.get("type") == "order"
        and action.get("grouping") == "positionTpsl"
    ):
        return False
    orders = action.get("orders")
    return (
        isinstance(orders, list)
        and bool(orders)
        and all(
            isinstance(o, Mapping)
            and o.get("r") is True
            and isinstance(o.get("t"), Mapping)
            and "trigger" in o["t"]
            for o in orders
        )
    )


def only_reduces(action: Any) -> bool:
    """An order action whose every order is reduce-only: it can shrink a position, never open one."""
    orders = action.get("orders") if isinstance(action, Mapping) and action.get("type") == "order" else None
    return (
        isinstance(orders, list)
        and bool(orders)
        and all(isinstance(o, Mapping) and o.get("r") is True for o in orders)
    )


class KillSwitchSet(RuntimeError):
    """The kill-switch file exists; the action was not sent."""


@dataclass(frozen=True)
class KillSwitch:
    path: Path
    closing: bool = False  # `hxt close` only: the user asked for less risk, so what only reduces passes

    def is_set(self) -> bool:
        try:
            os.lstat(self.path)
        except FileNotFoundError:
            return False
        except OSError:
            return True  # cannot tell: fail closed
        return True

    def check(self, action: Mapping[str, Any]) -> None:
        kind = action.get("type") if isinstance(action, Mapping) else None
        if kind in ALLOWED_WHEN_SET or is_position_bracket(action):
            return
        if self.closing and only_reduces(action):
            return
        if self.is_set():
            raise KillSwitchSet(
                f"the kill switch is set ({self.path} exists): {kind!r} refused; only cancels and position brackets pass. "
                "Remove the file yourself to resume."
            )
