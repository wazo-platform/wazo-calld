# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase

from hamcrest import assert_that, calling, equal_to, raises

from ..ari_ import CachingRepository

TIMEOUT = 10
FAST = 1
VARIABLE = 'CHANNEL(pjsip,call-id)'


class FakeChannelRepository:
    def __init__(self):
        self.requests = []
        self._requests_lock = threading.Lock()
        self.blocked_channels = {}
        self.entered = {}
        self.errors = {}

    def block(self, channel_id):
        self.blocked_channels[channel_id] = threading.Event()
        self.entered[channel_id] = threading.Event()
        return self.blocked_channels[channel_id]

    def getChannelVar(self, channelId, variable):
        with self._requests_lock:
            self.requests.append((channelId, variable))
        if channelId in self.blocked_channels:
            self.entered[channelId].set()
            self.blocked_channels[channelId].wait(TIMEOUT)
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
        release = self.ari.block(channel_id)
        future = self.executor.submit(
            self.repository.getChannelVar, channelId=channel_id, variable=variable
        )
        assert self.ari.entered[channel_id].wait(TIMEOUT)
        return release, future

    def test_stuck_read_does_not_block_other_channels(self):
        release, _ = self._start_stuck_read('1.1')

        other = self.executor.submit(
            self.repository.getChannelVar, channelId='2.2', variable=VARIABLE
        )

        assert_that(other.result(FAST), equal_to({'value': f'2.2-{VARIABLE}'}))
        release.set()

    def test_concurrent_misses_on_one_channel_send_one_request(self):
        release, first = self._start_stuck_read('1.1')
        second = self.executor.submit(
            self.repository.getChannelVar, channelId='1.1', variable=VARIABLE
        )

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

    def test_hang_up_releases_the_channel_lock(self):
        self.repository.getChannelVar(channelId='1.1', variable=VARIABLE)

        self.repository.on_hang_up(Channel('1.1'), {})

        assert_that(self.repository._channel_locks, equal_to({}))

    def test_read_that_ends_after_hang_up_is_not_cached(self):
        release, stuck = self._start_stuck_read('1.1')

        self.repository.on_hang_up(Channel('1.1'), {})
        release.set()

        assert_that(stuck.result(TIMEOUT), equal_to({'value': f'1.1-{VARIABLE}'}))
        assert_that(self.repository._variable_cache, equal_to({}))
        assert_that(self.repository._channel_locks, equal_to({}))


class Channel:
    def __init__(self, id_):
        self.id = id_
