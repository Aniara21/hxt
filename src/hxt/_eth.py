"""The Ethereum signing libraries, imported without their side effect on the interpreter.

`py_ecc` (pulled in by `eth-account`) runs `sys.setrecursionlimit(100000)` when it is imported. That changes the
whole process: a runaway recursion at that limit can overflow the C stack instead of raising. Every module here
imports these names from this one, and the limit is restored at once.
"""

from __future__ import annotations

import sys

_limit = sys.getrecursionlimit()
try:
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from eth_utils import keccak, to_hex
finally:
    sys.setrecursionlimit(_limit)

__all__ = ["Account", "encode_typed_data", "keccak", "to_hex"]
