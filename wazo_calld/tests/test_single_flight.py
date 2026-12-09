# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase

from hamcrest import assert_that, calling, contains_exactly, empty, equal_to, raises

from ..single_flight import SingleFlight

TIMEOUT = 10
FAST = 1


class BlockedCall:
    def __init__(self, result='value', error=None):
        self.result = result
        self.error = error
        self.calls = 0
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self):
        self.calls += 1
        self.entered.set()
        self.release.wait(TIMEOUT)
        if self.error:
            raise self.error
        return self.result


class TestSingleFlight(TestCase):
    def setUp(self):
        self.flight: SingleFlight[str, str] = SingleFlight()
        self.executor = ThreadPoolExecutor(max_workers=4)

    def tearDown(self):
        self.executor.shutdown(wait=True)

    def _start(self, key, fn, **kwargs):
        future = self.executor.submit(self.flight, key, fn, **kwargs)
        assert fn.entered.wait(TIMEOUT)
        return future

    def _join(self, key, fn, **kwargs):
        waiters = self.flight.waiters(key)
        future = self.executor.submit(self.flight, key, fn, **kwargs)
        deadline = time.monotonic() + TIMEOUT
        while self.flight.waiters(key) == waiters:
            assert time.monotonic() < deadline, 'caller did not join the flight'
            time.sleep(0.001)
        return future

    def test_concurrent_calls_of_one_key_run_once(self):
        fn = BlockedCall()
        first = self._start('k', fn)
        second = self._join('k', fn)

        fn.release.set()

        assert_that(first.result(TIMEOUT), equal_to('value'))
        assert_that(second.result(TIMEOUT), equal_to('value'))
        assert_that(fn.calls, equal_to(1))

    def test_calls_of_other_keys_do_not_wait(self):
        fn = BlockedCall()
        self._start('k', fn)

        other = self.executor.submit(self.flight, 'other', lambda: 'other value')

        assert_that(other.result(FAST), equal_to('other value'))
        fn.release.set()

    def test_error_is_given_to_every_caller(self):
        fn = BlockedCall(error=RuntimeError('timeout'))
        first = self._start('k', fn)
        second = self._join('k', fn)

        fn.release.set()

        assert_that(calling(first.result).with_args(TIMEOUT), raises(RuntimeError))
        assert_that(calling(second.result).with_args(TIMEOUT), raises(RuntimeError))
        assert_that(fn.calls, equal_to(1))

    def test_call_after_the_end_of_a_flight_runs_again(self):
        self.flight('k', lambda: 'first')

        assert_that(self.flight('k', lambda: 'second'), equal_to('second'))

    def test_on_success_receives_the_result(self):
        results: list[str] = []

        self.flight('k', lambda: 'value', on_success=results.append)

        assert_that(results, contains_exactly('value'))

    def test_on_success_is_not_called_after_forget(self):
        results: list[str] = []
        fn = BlockedCall()
        flight = self._start('k', fn, on_success=results.append)

        self.flight.forget(lambda key: key == 'k')
        fn.release.set()

        assert_that(flight.result(TIMEOUT), equal_to('value'))
        assert_that(results, empty())

    def test_forget_lets_a_new_call_start(self):
        fn = BlockedCall()
        self._start('k', fn)

        self.flight.forget(lambda key: key == 'k')
        new = self.executor.submit(self.flight, 'k', lambda: 'new value')

        assert_that(new.result(FAST), equal_to('new value'))
        fn.release.set()

    def test_forget_keeps_other_keys(self):
        results: list[str] = []
        fn = BlockedCall()
        flight = self._start('k', fn, on_success=results.append)

        self.flight.forget(lambda key: key == 'other')
        fn.release.set()

        assert_that(flight.result(TIMEOUT), equal_to('value'))
        assert_that(results, contains_exactly('value'))

    def test_no_flight_is_kept_after_a_call(self):
        self.flight('k', lambda: 'value')

        assert_that(len(self.flight), equal_to(0))

    def test_no_flight_is_kept_after_a_failed_call(self):
        def fail():
            raise RuntimeError('boom')

        assert_that(calling(self.flight).with_args('k', fail), raises(RuntimeError))

        assert_that(len(self.flight), equal_to(0))

    def test_no_flight_is_kept_after_a_base_exception(self):
        def interrupt():
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            self.flight('k', interrupt)

        assert_that(len(self.flight), equal_to(0))
