# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import threading
from collections.abc import Callable, Hashable
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Generic, TypeVar

K = TypeVar('K', bound=Hashable)
V = TypeVar('V')


@dataclass
class _Flight(Generic[V]):
    future: Future[V] = field(default_factory=Future)
    waiters: int = 0


class SingleFlight(Generic[K, V]):
    """Run one call per key at a time; concurrent callers of a key share it.

    The first caller of a key runs `fn`; callers that arrive while it runs
    wait and get the same result or the same exception.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._flights: dict[K, _Flight[V]] = {}

    def __call__(
        self,
        key: K,
        fn: Callable[[], V],
        on_success: Callable[[V], None] | None = None,
    ) -> V:
        """`on_success` runs with the result unless the key was forgotten
        during the call, atomically with respect to `forget`."""
        with self._lock:
            flight = self._flights.get(key)
            if flight is None:
                flight = self._flights[key] = _Flight()
                is_owner = True
            else:
                flight.waiters += 1
                is_owner = False
        if not is_owner:
            return flight.future.result()

        try:
            result = fn()
        except BaseException as e:
            with self._lock:
                self._remove(key, flight)
            flight.future.set_exception(e)
            raise
        with self._lock:
            if self._remove(key, flight) and on_success:
                on_success(result)
        flight.future.set_result(result)
        return result

    def forget(self, predicate: Callable[[K], bool]) -> None:
        """Detach the calls of matching keys: their callers still get the
        result, but `on_success` does not run and new calls start a new one."""
        with self._lock:
            for key in [key for key in self._flights if predicate(key)]:
                del self._flights[key]

    def waiters(self, key: K) -> int:
        with self._lock:
            flight = self._flights.get(key)
            return flight.waiters if flight else 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._flights)

    def _remove(self, key: K, flight: _Flight[V]) -> bool:
        # caller holds self._lock; False if the key was forgotten meanwhile
        if self._flights.get(key) is not flight:
            return False
        del self._flights[key]
        return True
