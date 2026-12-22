import socket

import pytest


def test_a_socket_cannot_reach_out() -> None:
    s = socket.socket()
    try:
        with pytest.raises(OSError, match="denied"):
            s.connect(("192.0.2.1", 443))
    finally:
        s.close()
    with pytest.raises(OSError):
        socket.getaddrinfo("example.invalid", 443)
