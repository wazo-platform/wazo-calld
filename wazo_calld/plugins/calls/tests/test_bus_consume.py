# Copyright 2023-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import threading
from unittest import TestCase
from unittest.mock import Mock, patch

from hamcrest import assert_that, calling, not_, raises

from wazo_calld.plugin_helpers import recording
from wazo_calld.plugin_helpers.exceptions import WazoAmidError

from ..bus_consume import CallsBusEventHandler
from ..exceptions import NoSuchCall
from . import attended_transfer_events as events


class TestCallsBusEventHandler(TestCase):
    def setUp(self):
        ami = Mock()
        ari = Mock()
        collectd = Mock()
        bus_publisher = Mock()
        self.services = Mock()
        xivo_uuid = Mock()
        dial_echo_manager = Mock()
        notifier = Mock()
        dnd_synchronizer = Mock()
        self.handler = CallsBusEventHandler(
            ami,
            ari,
            collectd,
            bus_publisher,
            self.services,
            xivo_uuid,
            dial_echo_manager,
            notifier,
            dnd_synchronizer,
        )

    def _make_channel(self, channel_id, name):
        channel = Mock()
        channel.id = channel_id
        channel.json = {'name': name}
        return channel

    def test_relay_channel_entered_bridge_skips_local_channels(self):
        pjsip_channel = self._make_channel('chan-1', 'PJSIP/abc-00000001')
        local_channel = self._make_channel('chan-2', 'Local/s@wazo-record;1')

        bridge = Mock()
        bridge.json = {'channels': ['chan-1', 'chan-2']}
        self.handler.ari.bridges.get.return_value = bridge
        self.handler.ari.channels.get.side_effect = lambda channelId: {
            'chan-1': pjsip_channel,
            'chan-2': local_channel,
        }[channelId]
        self.services.conversation_direction_from_channels.return_value = 'internal'
        self.handler.ari.channels.getChannelVar.return_value = {
            'value': 'internal',
        }

        event = {
            'Uniqueid': 'chan-1',
            'BridgeUniqueid': 'bridge-1',
            'BridgeNumChannels': '2',
        }
        self.handler._relay_channel_entered_bridge(event)

        self.services.make_call_from_channel.assert_called_once_with(
            self.handler.ari, pjsip_channel
        )
        self.handler.notifier.call_updated.assert_called_once()

    def test_relay_channel_left_bridge_skips_local_channels(self):
        pjsip_channel = self._make_channel('chan-1', 'PJSIP/abc-00000001')
        local_channel = self._make_channel('chan-2', 'Local/s@wazo-record;1')

        bridge = Mock()
        bridge.json = {'channels': ['chan-1', 'chan-2']}
        self.handler.ari.bridges.get.return_value = bridge
        self.handler.ari.channels.get.side_effect = lambda channelId: {
            'chan-1': pjsip_channel,
            'chan-2': local_channel,
        }[channelId]
        self.services.conversation_direction_from_channels.return_value = 'internal'
        self.handler.ari.channels.getChannelVar.return_value = {
            'value': 'internal',
        }

        event = {
            'Uniqueid': 'chan-2',
            'BridgeUniqueid': 'bridge-1',
            'BridgeNumChannels': '1',
        }
        self.handler._relay_channel_left_bridge(event)

        self.services.make_call_from_channel.assert_called_once_with(
            self.handler.ari, pjsip_channel
        )
        self.handler.notifier.call_updated.assert_called_once()

    @patch('wazo_calld.plugins.calls.bus_consume.recording')
    def test_attended_transfer_announces_recordings(self, mock_recording):
        event = {
            'Result': 'Success',
            'TransfereeUniqueid': 'chan-transferee',
            'TransferTargetUniqueid': 'chan-target',
        }

        self.handler._attended_transfer(event)

        mock_recording.announce_active_recordings.assert_called_once_with(
            self.handler.ari,
            self.handler.ami,
            ['chan-transferee', 'chan-target'],
        )

    @patch('wazo_calld.plugins.calls.bus_consume.recording')
    def test_attended_transfer_failure_does_not_announce(self, mock_recording):
        event = {'Result': 'Fail'}

        self.handler._attended_transfer(event)

        mock_recording.announce_active_recordings.assert_not_called()

    def test_relay_channel_answered_channel_is_gone(self):
        uniqueid = '123456789.1234'
        event = {
            'ChannelStateDesc': 'Up',
            'Uniqueid': uniqueid,
            'Channel': 'PJSIP/foobar',
        }

        self.services.set_answered_time.side_effect = NoSuchCall(uniqueid)

        assert_that(
            calling(self.handler._relay_channel_answered).with_args(event),
            not_(raises(Exception)),
        )

    def test_dnd_enabled_pauses_the_group_member(self):
        self.handler._users_services_dnd_updated(
            {'user_uuid': 'user-uuid', 'enabled': True}
        )

        self.handler.dnd_synchronizer.pause_member.assert_called_once_with('user-uuid')
        self.handler.dnd_synchronizer.unpause_member.assert_not_called()

    def test_dnd_disabled_unpauses_the_group_member(self):
        self.handler._users_services_dnd_updated(
            {'user_uuid': 'user-uuid', 'enabled': False}
        )

        self.handler.dnd_synchronizer.unpause_member.assert_called_once_with(
            'user-uuid'
        )
        self.handler.dnd_synchronizer.pause_member.assert_not_called()

    def test_dnd_update_tolerates_a_user_in_no_group(self):
        error = WazoAmidError(Mock(), Mock())
        error.details = {'original_error': 'Interface not found'}
        self.handler.dnd_synchronizer.pause_member.side_effect = error

        assert_that(
            calling(self.handler._users_services_dnd_updated).with_args(
                {'user_uuid': 'user-uuid', 'enabled': True}
            ),
            not_(raises(Exception)),
        )

    def test_fully_booted_synchronizes_dnd(self):
        self.handler._asterisk_fully_booted({'Event': 'FullyBooted'})

        for thread in threading.enumerate():
            if thread.name == 'group-dnd-synchronizer':
                thread.join(timeout=5)

        self.handler.dnd_synchronizer.synchronize.assert_called_once_with()

    @patch('wazo_calld.plugins.calls.bus_consume.DND_SYNCHRONIZATION_RETRY_DELAYS', ())
    def test_dnd_synchronization_failure_is_swallowed(self):
        self.handler.dnd_synchronizer.synchronize.side_effect = Exception('boom')

        assert_that(calling(self.handler._synchronize_dnd), not_(raises(Exception)))


DIRECT_USER_EVENT = events.with_chan_variables(
    events.DIRECT_USER_AS_RECEIVED, events.DIRECT_USER_CHAN_VARIABLES
)


class TestAttendedTransferEvent(TestCase):
    def setUp(self):
        self.ami = Mock()
        self.ari = Mock()
        self.services = Mock()
        self.handler = CallsBusEventHandler(
            self.ami,
            self.ari,
            Mock(),
            Mock(),
            self.services,
            Mock(),
            Mock(),
            Mock(),
            Mock(),
        )
        patcher = patch.object(recording, 'announce_active_recordings')
        self.replay = patcher.start()
        self.addCleanup(patcher.stop)

    def _transfer_event(self, result):
        return {
            'Result': result,
            'TransfereeUniqueid': 'transferee-id',
            'TransferTargetUniqueid': 'target-id',
        }

    def assert_nothing_started(self):
        self.ari.channels.get.assert_not_called()
        self.services.user_records_incoming.assert_not_called()
        self.services.record_start_after_transfer.assert_not_called()

    def test_failed_transfer_replays_nothing(self):
        self.handler._attended_transfer(self._transfer_event('Fail'))

        self.replay.assert_not_called()

    def test_successful_transfer_replays_the_staying_channels(self):
        self.handler._attended_transfer(self._transfer_event('Success'))

        self.replay.assert_called_once_with(
            self.ari, self.ami, ['transferee-id', 'target-id']
        )

    def test_failed_transfer_starts_nothing(self):
        self.handler._attended_transfer(dict(DIRECT_USER_EVENT, Result='Fail'))

        self.assert_nothing_started()

    def test_event_from_an_older_amid_starts_nothing(self):
        self.handler._attended_transfer(events.DIRECT_USER_AS_RECEIVED)

        self.assert_nothing_started()

    def test_one_transferer_variables_as_text_starts_nothing(self):
        as_received = events.DIRECT_USER_AS_RECEIVED
        for header in ('OrigTransfererChanVariable', 'SecondTransfererChanVariable'):
            event = dict(DIRECT_USER_EVENT, **{header: as_received[header]})

            self.handler._attended_transfer(event)

            self.assert_nothing_started()

    def test_event_without_a_channel_id_starts_nothing(self):
        headers = (
            'OrigTransfererUniqueid',
            'TransfereeUniqueid',
            'SecondTransfererUniqueid',
            'TransferTargetUniqueid',
        )
        for header in headers:
            event = {k: v for k, v in DIRECT_USER_EVENT.items() if k != header}

            self.handler._attended_transfer(event)

            self.assert_nothing_started()

    def test_event_with_a_malformed_transferer_id_starts_nothing(self):
        for malformed in ('', '1700000150', '1700000150.x'):
            event = dict(DIRECT_USER_EVENT, SecondTransfererUniqueid=malformed)

            self.handler._attended_transfer(event)

            self.assert_nothing_started()
