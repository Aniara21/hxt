"""Millisecond nonces, strictly increasing within a process and across every process that shares the nonce file.

The venue keeps each signer's highest nonces and refuses a nonce it has seen, and one outside a window around its
own clock (two days back, one day ahead). Two processes signing with one agent key, unlocked, would draw the same
millisecond; so the read-increment-write holds an exclusive `flock` on a sibling lock file, and the last nonce is
written to disk (owner-only) so it survives a restart. A nonce file that cannot be read stops the tool rather
than starting again from the clock: another process may be signing. A refusal here is definite, nothing was sent.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

DAY_MS = 86_400_000


class NonceRefused(RuntimeError):
    """No nonce can be drawn safely."""


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _write_atomic(path: Path, payload: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)


@dataclass
class NonceSource:
    path: Path | None = None
    clock_ms: Callable[[], int] = _now_ms
    _last: int = field(default=0)

    def _persisted(self) -> int:
        assert self.path is not None
        if not self.path.exists():
            return 0
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))["nonce"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise NonceRefused(
                f"{self.path}: damaged nonce file; if no other hxt is running, delete it and run again"
            ) from exc
        if type(value) is not int or value < 0:
            raise NonceRefused(
                f"{self.path}: damaged nonce file (not a non-negative integer); if no other hxt is running, delete it and run again"
            )
        return value

    def _next(self, floor: int) -> int:
        now = self.clock_ms()
        n = max(now, floor + 1)
        if n > now + DAY_MS - 60_000:
            raise NonceRefused(
                "the next nonce is almost a day ahead of this machine's clock (did the clock go back?); "
                "the venue would refuse it"
            )
        return n

    def next(self) -> int:
        if self.path is None:
            self._last = self._next(self._last)
            return self._last
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.path.with_name(self.path.name + ".lock")
        fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # released when the file closes; never held across a request
            self._last = self._next(max(self._last, self._persisted()))
            _write_atomic(self.path, {"nonce": self._last})
        return self._last
