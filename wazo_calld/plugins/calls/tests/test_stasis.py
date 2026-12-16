# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from unittest import TestCase
from unittest.mock import Mock

from ..stasis import CallsStasis


class TestCallsStasis(TestCase):
    def setUp(self):
        self.services = Mock()
        self.notifier = Mock()
        self.stasis = CallsStasis(
            Mock(), Mock(), Mock(), self.services, self.notifier, Mock(), Mock()
        )

    def _channel_destroyed(self, name):
        channel = Mock(id='chan-2')
        event = {'type': 'ChannelDestroyed', 'channel': {'name': name}, 'cause': 16}
        return channel, event

    def test_relay_channel_hung_up(self):
        self.services.channel_destroyed_event.return_value = Mock(is_autoprov=False)

        self.stasis.relay_channel_hung_up(*self._channel_destroyed('PJSIP/abc-0001'))

        self.notifier.call_ended.assert_called_once()

    def test_relay_channel_hung_up_skips_snoop_channels(self):
        self.stasis.relay_channel_hung_up(
            *self._channel_destroyed('Snoop/chan-1-00000001')
        )

        self.services.channel_destroyed_event.assert_not_called()
        self.notifier.call_ended.assert_not_called()
