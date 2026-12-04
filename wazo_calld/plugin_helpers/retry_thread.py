# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from itertools import repeat
from threading import Event, Thread
from typing import Any

logger = logging.getLogger(__name__)


def _schedule(delays: Iterable[float]) -> Iterator[float]:
    remaining = iter(delays)
    try:
        first = next(remaining)
    except StopIteration:
        raise ValueError('delays must not be empty') from None
    return _repeat_last(first, remaining)


def _repeat_last(first: float, remaining: Iterator[float]) -> Iterator[float]:
    delay = first
    yield delay
    for delay in remaining:
        yield delay
    yield from repeat(delay)


class RetryThread:
    """Runs `task` in a thread named `name` until it returns a truthy value,
    then calls `on_success`, unless `stop()` came first.

    A falsy return or an exception is retried after the next delay of `delays`;
    once a finite `delays` runs out, its last delay repeats.
    `stop()` interrupts a wait, not a task call in flight; a success that ends
    after `stop()` does not call `on_success`.
    """

    def __init__(
        self,
        name: str,
        task: Callable[[], Any],
        on_success: Callable[[], Any],
        delays: Iterable[float],
    ):
        self.name = name
        self._task = task
        self._on_success = on_success
        self._delays = _schedule(delays)
        self._stop_event = Event()
        self._thread: Thread | None = None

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
        try:
            self._on_success()
        except Exception:
            logger.exception('%s: on_success failed', self.name)

    def _attempt(self) -> bool:
        try:
            if self._task():
                return True
        except Exception as e:
            self._log_exception(e)
        if self._stop_event.is_set():
            return False
        delay = next(self._delays)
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
