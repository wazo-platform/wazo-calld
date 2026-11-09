# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Sequence
from itertools import chain, repeat
from threading import Event, Thread
from typing import Any

import requests

logger = logging.getLogger(__name__)


def _schedule(delays: Sequence[float]) -> Iterator[float]:
    return chain(delays, repeat(delays[-1]))


class RetryThread:
    """Runs `task` in a thread named `name` until it returns a truthy value,
    then calls each subscriber, unless `stop()` came first.

    A falsy return or an exception is retried after the next delay of `delays`
    (`timeout_delays` after a `requests.ReadTimeout`), the last one repeating.
    `stop()` interrupts a wait, not a task call in flight; a success that ends
    after `stop()` calls no subscriber.
    Subscribe before `start()`: the list is not locked.
    """

    def __init__(
        self,
        name: str,
        task: Callable[[], Any],
        delays: Sequence[float],
        timeout_delays: Sequence[float] | None = None,
    ):
        self.name = name
        self._task = task
        self._delays = _schedule(delays)
        self._timeout_delays = _schedule(
            delays if timeout_delays is None else timeout_delays
        )
        self._stop_event = Event()
        self._subscribers: list[Callable[[], Any]] = []
        self._thread: Thread | None = None

    def subscribe(self, callback: Callable[[], Any]) -> None:
        self._subscribers.append(callback)

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError(f'{self.name} retry thread already started')
        self._thread = Thread(target=self._run, name=self.name)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            logger.debug('joining %s retry thread...', self.name)
            self._thread.join()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            if self._attempt():
                break
        if self._stop_event.is_set():
            return
        for subscriber in self._subscribers:
            try:
                subscriber()
            except Exception:
                logger.exception('%s: a subscriber failed', self.name)

    def _attempt(self) -> bool:
        try:
            if self._task():
                return True
            delay = next(self._delays)
        except requests.ReadTimeout as e:
            self._log_exception(e)
            delay = next(self._timeout_delays)
        except Exception as e:
            self._log_exception(e)
            delay = next(self._delays)
        if self._stop_event.is_set():
            return False
        logger.warning('%s not ready, retrying in %g seconds...', self.name, delay)
        self._stop_event.wait(delay)
        return False

    def _log_exception(self, exception: Exception) -> None:
        logger.debug(
            '%s: %s: %s',
            self.name,
            type(exception).__name__,
            exception,
            exc_info=exception,
        )
