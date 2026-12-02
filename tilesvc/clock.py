"""Simulated clock.

Every component in this service (publisher, index manager, mirrors, readers)
takes its notion of "now" from a :class:`Clock`.  Nothing calls ``time.time``
directly, so whole scenarios can be run forward instantly and deterministically.

Two clocks are provided:

``ManualClock``
    A clock whose time only moves when told to.

``SystemClock``
    Wraps the wall clock; optional offset lets a test fast-forward the wall
    clock by a fixed amount.
"""

from __future__ import annotations

import threading
import time


class Clock:
    """Interface: seconds as a float.  Values are never allowed to go backwards."""

    def now(self) -> float:  # pragma: no cover - interface
        raise NotImplementedError


class ManualClock(Clock):
    def __init__(self, start: float = 0.0) -> None:
        self._t = float(start)
        self._lock = threading.Lock()

    def now(self) -> float:
        with self._lock:
            return self._t

    def advance(self, seconds: float) -> float:
        if seconds < 0:
            raise ValueError("clock cannot move backwards")
        with self._lock:
            self._t += float(seconds)
            return self._t

    def set(self, t: float) -> float:
        with self._lock:
            if t < self._t:
                raise ValueError("clock cannot move backwards")
            self._t = float(t)
            return self._t


class SystemClock(Clock):
    def __init__(self, offset: float = 0.0, epoch: float | None = None) -> None:
        self._offset = float(offset)
        # A test that wants "now" to start at zero can pass epoch=0 and advance
        # the offset explicitly; by default we use the real wall clock.
        self._epoch = time.time() if epoch is None else float(epoch)

    def now(self) -> float:
        return self._epoch + self._offset

    def advance(self, seconds: float) -> float:
        self._offset += float(seconds)
        return self.now()


def clock_now(clock: Clock | None) -> float:
    return (clock or _DEFAULT).now()


_DEFAULT = SystemClock()
