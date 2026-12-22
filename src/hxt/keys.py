"""The one key the tool holds: an agent (API wallet) key, read from an owner-only file.

The tool never asks for, reads or stores any other secret. It refuses:

- a key file that is a symbolic link, not a regular file, not owned by the user running the tool, or readable or
  writable by anyone else (mode 600 or 400 pass);
- a file that does not hold exactly one 32-byte hex key;
- the account's own key (the master key): the address the key derives must differ from the account address the
  configuration names. An agent key can trade but cannot withdraw; the master key can do both and never belongs on
  a machine that runs a bot;
- a key the venue does not know as an agent of that account (`check_role`, on the answer to `userRole`): another main
  wallet's key, or another account's agent, would trade an account this tool is not reading.

The key lives in a private attribute, never in a repr, an error message or a log line.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hxt._eth import Account
from hxt.l1sign import sign_l1_action
from hxt.wire import check_address

MAX_FILE_BYTES = 200


class KeyRefused(ValueError):
    """A key file or key this tool will not use. The message never contains the key."""


class AgentKey:
    __slots__ = ("__key", "address")

    def __init__(self, key: str, address: str) -> None:
        self.__key = key
        self.address = address

    def __repr__(self) -> str:
        return f"AgentKey({self.address})"

    __str__ = __repr__

    def __reduce__(self) -> Any:
        raise TypeError("an agent key is not serialisable")

    def sign_l1(
        self, action: Mapping[str, Any], nonce: int, *, is_mainnet: bool, expires_after: int | None = None
    ) -> dict[str, Any]:
        """Sign an action the schema accepts. An expiry must lie after the nonce (both are milliseconds)."""
        if expires_after is not None and (type(expires_after) is not int or expires_after <= nonce):
            raise KeyRefused("expires_after must be an integer after the nonce")
        return sign_l1_action(self.__key, action, nonce, is_mainnet=is_mainnet, expires_after=expires_after)


def load_agent_key(path: Path, *, account_address: str) -> AgentKey:
    account = check_address(account_address.lower() if isinstance(account_address, str) else account_address)
    # One open, then every check on the descriptor and the read from it: nothing can swap the file in between.
    # O_NOFOLLOW refuses a link in the last component; O_NONBLOCK keeps a FIFO from hanging the open.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise KeyRefused(f"{path}: no such file") from exc
    except OSError as exc:  # ELOOP for a link, EACCES, ...
        raise KeyRefused(
            f"{path}: not a regular file that opens without following a link ({type(exc).__name__})"
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise KeyRefused(f"{path}: not a regular file (a link, a FIFO or a device is refused)")
        if st.st_uid != os.getuid():
            raise KeyRefused(f"{path}: owned by another user")
        if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise KeyRefused(f"{path}: mode {oct(st.st_mode & 0o777)}; it must be owner-only (chmod 600)")
        if st.st_size > MAX_FILE_BYTES:
            raise KeyRefused(f"{path}: too large to be one key")
        raw = b""
        while chunk := os.read(fd, MAX_FILE_BYTES + 1 - len(raw)):
            raw += chunk
            if len(raw) > MAX_FILE_BYTES:
                raise KeyRefused(f"{path}: too large to be one key")
    finally:
        os.close(fd)
    try:
        text = raw.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise KeyRefused(f"{path}: not one 32-byte hex key") from exc
    if len(text) == 64:
        text = "0x" + text
    if not (len(text) == 66 and text[:2] == "0x" and all(c in "0123456789abcdefABCDEF" for c in text[2:])):
        raise KeyRefused(f"{path}: not one 32-byte hex key (64 hex digits, with or without 0x)")
    try:
        address = Account.from_key(text).address.lower()
    except ValueError as exc:
        raise KeyRefused(f"{path}: not a valid key ({type(exc).__name__})") from exc
    if address == account:
        raise KeyRefused(
            "this is the account's own (master) key. Create an agent wallet, approve it from the account, "
            "and give the tool only the agent's key"
        )
    return AgentKey(text, address)


class RoleUnread(ValueError):
    """The venue's answer does not say whose key this is."""


def role_request(address: str) -> dict[str, Any]:
    return {"type": "userRole", "user": address}


def check_role(answer: Any, account: str) -> None:
    """Return when the venue says the key is an agent of `account`. `KeyRefused` when it says anything else,
    `RoleUnread` when the answer has a shape this tool does not know."""
    role = answer.get("role") if isinstance(answer, Mapping) else None
    if role == "agent":
        data = answer.get("data")
        user = data.get("user") if isinstance(data, Mapping) else None
        if not isinstance(user, str):
            raise RoleUnread(f"an agent of no named account: {answer!r}")
        if user.lower() != account.lower():
            raise KeyRefused(
                "this key is an API wallet of another account, not of the one the configuration names"
            )
    elif role in ("user", "vault", "subAccount"):
        raise KeyRefused(
            "this is a main wallet's key, not an API wallet's. Take it off this machine, create an API wallet on the "
            "venue's API page and give the tool only that key"
        )
    elif role == "missing":
        raise KeyRefused(
            "the venue does not know this key: the API wallet is not approved, or it has expired or been removed"
        )
    else:
        raise RoleUnread(f"not an answer this tool knows: {answer!r}")
