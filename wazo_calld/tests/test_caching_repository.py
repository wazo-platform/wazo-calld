# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import patch

from hamcrest import assert_that, calling, equal_to, raises

from ..ari_ import CachingRepository

TIMEOUT = 10
FAST = 1
VARIABLE = 'WAZO_USER_OUTGOING_CALL'


class FakeChannelRepository:
    def __init__(self):
        self.requests = []
        self._requests_lock = threading.Lock()
        self.blocked_channels = {}
        self.entered = {}
        self.errors = {}

    def block(self, channel_id, variable):
        key = (channel_id, variable)
        self.blocked_channels[key] = threading.Event()
        self.entered[key] = threading.Event()
        return self.blocked_channels[key]

    def getChannelVar(self, channelId, variable):
        with self._requests_lock:
            self.requests.append((channelId, variable))
        key = (channelId, variable)
        if key in self.blocked_channels:
            self.entered[key].set()
            self.blocked_channels[key].wait(TIMEOUT)
        if channelId in self.errors:
            raise self.errors.pop(channelId)
        return {'value': f'{channelId}-{variable}'}

    def requests_for(self, channel_id, variable):
        return self.requests.count((channel_id, variable))


class TestCachingRepository(TestCase):
    def setUp(self):
        self.ari = FakeChannelRepository()
        self.repository = CachingRepository(self.ari)
        self.executor = ThreadPoolExecutor(max_workers=4)

    def tearDown(self):
        for event in self.ari.blocked_channels.values():
            event.set()
        self.executor.shutdown(wait=True)

    def _start_stuck_read(self, channel_id, variable=VARIABLE):
        release = self.ari.block(channel_id, variable)
        future = self.executor.submit(
            self.repository.getChannelVar, channelId=channel_id, variable=variable
        )
        assert self.ari.entered[(channel_id, variable)].wait(TIMEOUT)
        return release, future

    def test_stuck_read_does_not_block_other_channels(self):
        release, _ = self._start_stuck_read('1.1')

        other = self.executor.submit(
            self.repository.getChannelVar, channelId='2.2', variable=VARIABLE
        )

        assert_that(other.result(FAST), equal_to({'value': f'2.2-{VARIABLE}'}))
        release.set()

    def _join_read(self, channel_id, variable=VARIABLE):
        key = (channel_id, variable)
        waiters = self.repository._flight.waiters(key)
        future = self.executor.submit(
            self.repository.getChannelVar, channelId=channel_id, variable=variable
        )
        deadline = time.monotonic() + TIMEOUT
        while self.repository._flight.waiters(key) == waiters:
            assert time.monotonic() < deadline, 'reader did not join the read'
            time.sleep(0.001)
        return future

    def test_concurrent_misses_on_one_channel_send_one_request(self):
        release, first = self._start_stuck_read('1.1')
        second = self._join_read('1.1')

        release.set()

        expected = {'value': f'1.1-{VARIABLE}'}
        assert_that(first.result(TIMEOUT), equal_to(expected))
        assert_that(second.result(TIMEOUT), equal_to(expected))
        assert_that(self.ari.requests_for('1.1', VARIABLE), equal_to(1))

    def test_cached_variable_is_read_during_a_stuck_read_on_the_same_channel(self):
        self.repository.getChannelVar(channelId='1.1', variable='WAZO_TENANT_UUID')
        release, _ = self._start_stuck_read('1.1')

        result = self.executor.submit(
            self.repository.getChannelVar,
            channelId='1.1',
            variable='WAZO_TENANT_UUID',
        ).result(FAST)

        assert_that(result, equal_to({'value': '1.1-WAZO_TENANT_UUID'}))
        release.set()

    def test_failed_read_is_fetched_again(self):
        self.ari.errors['1.1'] = RuntimeError('boom')

        assert_that(
            calling(self.repository.getChannelVar).with_args(
                channelId='1.1', variable=VARIABLE
            ),
            raises(RuntimeError),
        )
        result = self.repository.getChannelVar(channelId='1.1', variable=VARIABLE)

        assert_that(result, equal_to({'value': f'1.1-{VARIABLE}'}))
        assert_that(self.ari.requests_for('1.1', VARIABLE), equal_to(2))

    def test_hang_up_forgets_the_channel(self):
        self.repository.getChannelVar(channelId='1.1', variable=VARIABLE)

        self.repository.on_hang_up(Channel('1.1'), {})
        self.repository.getChannelVar(channelId='1.1', variable=VARIABLE)

        assert_that(self.ari.requests_for('1.1', VARIABLE), equal_to(2))

    def test_stuck_read_does_not_block_other_variables_of_the_channel(self):
        release, _ = self._start_stuck_read('1.1')

        other = self.executor.submit(
            self.repository.getChannelVar,
            channelId='1.1',
            variable='WAZO_TENANT_UUID',
        )

        assert_that(other.result(FAST), equal_to({'value': '1.1-WAZO_TENANT_UUID'}))
        release.set()

    def test_no_lock_is_kept_after_a_read(self):
        self.repository.getChannelVar(channelId='1.1', variable=VARIABLE)

        assert_that(len(self.repository._flight), equal_to(0))

    def test_no_lock_is_kept_after_a_failed_read(self):
        self.ari.errors['1.1'] = RuntimeError('channel not found')

        assert_that(
            calling(self.repository.getChannelVar).with_args(
                channelId='1.1', variable=VARIABLE
            ),
            raises(RuntimeError),
        )

        assert_that(len(self.repository._flight), equal_to(0))

    def test_read_after_hang_up_does_not_leak_a_lock(self):
        self.repository.on_hang_up(Channel('1.1'), {})
        self.ari.errors['1.1'] = RuntimeError('channel not found')

        assert_that(
            calling(self.repository.getChannelVar).with_args(
                channelId='1.1', variable=VARIABLE
            ),
            raises(RuntimeError),
        )

        assert_that(len(self.repository._flight), equal_to(0))

    def test_failed_read_fails_its_waiters_with_one_request(self):
        release, first = self._start_stuck_read('1.1')
        second = self._join_read('1.1')
        self.ari.errors['1.1'] = RuntimeError('timeout')

        release.set()

        assert_that(calling(first.result).with_args(TIMEOUT), raises(RuntimeError))
        assert_that(calling(second.result).with_args(TIMEOUT), raises(RuntimeError))
        assert_that(self.ari.requests_for('1.1', VARIABLE), equal_to(1))
        assert_that(len(self.repository._flight), equal_to(0))

    def _start_read_that_waits_after_its_cache_miss(self, channel_id):
        missed, resume = threading.Event(), threading.Event()
        test_thread = threading.current_thread()
        get_cached_variable = self.repository._get_cached_variable

        def miss_then_wait(channel_id, variable):
            value = get_cached_variable(channel_id, variable)
            if threading.current_thread() is not test_thread and not missed.is_set():
                missed.set()
                resume.wait(TIMEOUT)
            return value

        patcher = patch.object(self.repository, '_get_cached_variable', miss_then_wait)
        patcher.start()
        self.addCleanup(patcher.stop)
        late = self.executor.submit(
            self.repository.getChannelVar, channelId=channel_id, variable=VARIABLE
        )
        assert missed.wait(TIMEOUT)
        return late, resume

    def test_read_that_misses_while_another_read_ends_sends_no_request(self):
        late, resume = self._start_read_that_waits_after_its_cache_miss('1.1')
        self.repository.getChannelVar(channelId='1.1', variable=VARIABLE)

        resume.set()

        assert_that(late.result(TIMEOUT), equal_to({'value': f'1.1-{VARIABLE}'}))
        assert_that(self.ari.requests_for('1.1', VARIABLE), equal_to(1))
        assert_that(len(self.repository._flight), equal_to(0))

    def test_read_that_misses_before_a_hang_up_does_not_cache_again(self):
        late, resume = self._start_read_that_waits_after_its_cache_miss('1.1')
        self.repository.getChannelVar(channelId='1.1', variable=VARIABLE)
        self.repository.on_hang_up(Channel('1.1'), {})

        resume.set()

        assert_that(late.result(TIMEOUT), equal_to({'value': f'1.1-{VARIABLE}'}))
        assert_that(self.repository._variable_cache, equal_to({}))

    def test_read_in_flight_at_the_hang_up_of_a_long_call_is_not_cached(self):
        started = int(time.time()) - 2 * CachingRepository.CHANNEL_CACHE_EXPIRATION
        long_call_id = f'{started}.1'
        self.repository._last_cache_cleanup = 0
        release, stuck = self._start_stuck_read(long_call_id)

        self.repository.on_hang_up(Channel(long_call_id), {})
        release.set()

        assert_that(
            stuck.result(TIMEOUT), equal_to({'value': f'{long_call_id}-{VARIABLE}'})
        )
        assert_that(self.repository._variable_cache, equal_to({}))

    def test_cleanup_does_not_stop_caching_of_a_live_long_call(self):
        started = int(time.time()) - 2 * CachingRepository.CHANNEL_CACHE_EXPIRATION
        long_call_id = f'{started}.1'
        self.repository.getChannelVar(channelId=long_call_id, variable=VARIABLE)
        self.repository._last_cache_cleanup = 0
        self.repository.on_hang_up(Channel('2.2'), {})

        self.repository.getChannelVar(channelId=long_call_id, variable=VARIABLE)
        self.repository.getChannelVar(channelId=long_call_id, variable=VARIABLE)

        assert_that(self.ari.requests_for(long_call_id, VARIABLE), equal_to(2))

    def test_cleanup_forgets_channels_hung_up_long_ago(self):
        self.repository.on_hang_up(Channel('1.1'), {})
        later = time.time() + 2 * CachingRepository.CHANNEL_CACHE_EXPIRATION
        self.repository._last_cache_cleanup = 0

        with patch('wazo_calld.ari_.time.time', return_value=later):
            self.repository.on_hang_up(Channel('2.2'), {})

        assert_that(self.repository._hung_up, equal_to({'2.2': later}))

    def test_read_that_ends_after_hang_up_is_not_cached(self):
        release, stuck = self._start_stuck_read('1.1')

        self.repository.on_hang_up(Channel('1.1'), {})
        release.set()

        assert_that(stuck.result(TIMEOUT), equal_to({'value': f'1.1-{VARIABLE}'}))
        assert_that(self.repository._variable_cache, equal_to({}))
        assert_that(len(self.repository._flight), equal_to(0))


class Channel:
    def __init__(self, id_):
        self.id = id_
