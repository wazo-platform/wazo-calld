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
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._flights: dict[K, _Flight[V]] = {}

    def __call__(self, key: K, fn: Callable[[], V]) -> V:
        with self._lock:
            flight = self._flights.get(key)
            is_owner = flight is None
            if flight is None:
                flight = self._flights[key] = _Flight()
            else:
                flight.waiters += 1
        if not is_owner:
            return flight.future.result()

        try:
            result = fn()
        except BaseException as e:
            flight.future.set_exception(e)
            raise
        else:
            flight.future.set_result(result)
            return result
        finally:
            with self._lock:
                del self._flights[key]

    def waiters(self, key: K) -> int:
        with self._lock:
            flight = self._flights.get(key)
            return flight.waiters if flight else 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._flights)
