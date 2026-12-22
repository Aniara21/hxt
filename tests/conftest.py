"""Every test here is hermetic: no socket may connect anywhere but loopback, and no key with value is used.

The only private key in these tests is the venue SDK test suite's published key, which holds nothing.
"""

from __future__ import annotations

import ipaddress
import socket
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SRC = Path(__file__).resolve().parents[1] / "src" / "hxt"
SDK_TEST_KEY = "0x0123456789012345678901234567890123456789012345678901234567890123"


def _loopback(address) -> bool:
    host = address[0] if isinstance(address, tuple) else address
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    real_connect = socket.socket.connect

    def guarded_connect(self, address):
        if not _loopback(address):
            raise OSError(f"network denied in tests: {address!r}")
        return real_connect(self, address)

    def guarded_getaddrinfo(host, *a, **k):
        raise OSError(f"name resolution denied in tests: {host!r}")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(OSError("denied")))
