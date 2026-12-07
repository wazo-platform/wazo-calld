# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import time

from hamcrest import assert_that, has_entries, has_item, has_length, less_than
from wazo_test_helpers import until

from .helpers.ari_ import MockChannel
from .helpers.base import IntegrationTest
from .helpers.calld import new_call_id
from .helpers.constants import VALID_TENANT
from .helpers.wait_strategy import CalldEverythingOkWaitStrategy

SIP_CALL_ID = 'CHANNEL(pjsip,call-id)'
STUCK_READ_SECONDS = 6
FAST_SECONDS = 2


class TestChannelVariableReadDuringStuckRead(IntegrationTest):
    asset = 'basic_rest'
    wait_strategy = CalldEverythingOkWaitStrategy()

    def setUp(self):
        super().setUp()
        self.ari.reset()
        self.confd.reset()
        self.stuck_id, self.other_id = new_call_id(), new_call_id()
        self.ari.set_channels(
            MockChannel(id=self.stuck_id, state='Up'),
            MockChannel(id=self.other_id, state='Up'),
        )
        self.ari.set_channel_variable(
            {
                self.stuck_id: {
                    'WAZO_TENANT_UUID': VALID_TENANT,
                    'CHANNEL(channeltype)': 'PJSIP',
                    SIP_CALL_ID: 'stuck-sip-call-id',
                },
                self.other_id: {'WAZO_TENANT_UUID': VALID_TENANT},
            }
        )

    def tearDown(self):
        self._wait_for_bus_consumer()
        super().tearDown()

    def test_stuck_read_does_not_delay_requests_on_other_channels(self):
        self._start_stuck_sip_call_id_read(self.stuck_id)

        duration = self._timed(self.calld_client.calls.hangup, self.other_id)

        assert_that(duration, less_than(FAST_SECONDS))

    def test_stuck_read_does_not_delay_other_variables_of_the_channel(self):
        self._start_stuck_sip_call_id_read(self.stuck_id)

        duration = self._timed(self.calld_client.calls.hangup, self.stuck_id)

        assert_that(duration, less_than(FAST_SECONDS))

    def test_concurrent_reads_of_one_variable_send_one_ari_request(self):
        self._start_stuck_sip_call_id_read(self.stuck_id)

        call = self.calld_client.calls.get_call(self.stuck_id)

        assert_that(call, has_entries(sip_call_id='stuck-sip-call-id'))
        assert_that(self._sip_call_id_reads(self.stuck_id), has_length(1))

    def _start_stuck_sip_call_id_read(self, channel_id):
        self.ari.set_channel_variable_delays(
            {channel_id: {SIP_CALL_ID: STUCK_READ_SECONDS}}
        )
        self.bus.send_ami_newchannel_event(channel_id)
        until.true(self._sip_call_id_reads, channel_id, timeout=10)

    def _sip_call_id_reads(self, channel_id):
        return [
            request
            for request in self.ari.requests()['requests']
            if request['method'] == 'GET'
            and request['path'] == f'/ari/channels/{channel_id}/variable'
            and ['variable', SIP_CALL_ID] in request['query']
        ]

    def _wait_for_bus_consumer(self):
        # bus events are handled in order: once this marker channel is
        # relayed, the stuck read before it is over
        marker_id = new_call_id()
        self.ari.set_channels(MockChannel(id=marker_id))
        self.ari.set_channel_variable(
            {
                marker_id: {
                    'WAZO_TENANT_UUID': VALID_TENANT,
                    'CHANNEL(channeltype)': 'PJSIP',
                    SIP_CALL_ID: 'marker-sip-call-id',
                }
            }
        )
        events = self.bus.accumulator(headers={'name': 'call_created'})

        self.bus.send_ami_newchannel_event(marker_id)

        def marker_relayed():
            assert_that(
                events.accumulate(),
                has_item(has_entries(data=has_entries(call_id=marker_id))),
            )

        until.assert_(marker_relayed, timeout=STUCK_READ_SECONDS + 10)

    @staticmethod
    def _timed(function, *args):
        start = time.monotonic()
        function(*args)
        return time.monotonic() - start
