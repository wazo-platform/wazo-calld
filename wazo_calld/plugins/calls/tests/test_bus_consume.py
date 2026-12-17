# Copyright 2023-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import threading
from unittest import TestCase
from unittest.mock import Mock, patch

from ari.exceptions import ARINotFound
from hamcrest import assert_that, calling, equal_to, has_properties, not_, raises

from wazo_calld.plugin_helpers import recording
from wazo_calld.plugin_helpers.exceptions import WazoAmidError

from ..bus_consume import CallsBusEventHandler
from ..exceptions import CallEventWithoutTenant, NoSuchCall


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
            Mock(),
        )

    def _make_channel(self, channel_id, name):
        channel = Mock()
        channel.id = channel_id
        channel.json = {'name': name}
        return channel

    def test_add_sip_call_id_sets_it_from_protocol_id(self):
        event = {'Channel': 'PJSIP/abc-00000001', 'Uniqueid': 'chan-1'}
        self.handler.ari.channels.get.return_value.json = {'protocol_id': 'the-call-id'}

        self.handler._add_sip_call_id(event)

        self.handler.ari.channels.getChannelVar.assert_not_called()
        self.handler.ari.channels.setChannelVar.assert_called_once_with(
            channelId='chan-1',
            variable='WAZO_SIP_CALL_ID',
            value='the-call-id',
            bypassStasis=True,
        )

    def test_add_sip_call_id_when_protocol_id_is_empty_sets_it_from_pjsip(self):
        event = {'Channel': 'PJSIP/abc-00000001', 'Uniqueid': 'chan-1'}
        self.handler.ari.channels.get.return_value.json = {'protocol_id': ''}
        self.handler.ari.channels.getChannelVar.return_value = {'value': 'the-call-id'}

        self.handler._add_sip_call_id(event)

        self.handler.ari.channels.getChannelVar.assert_called_once_with(
            channelId='chan-1', variable='CHANNEL(pjsip,call-id)'
        )
        self.handler.ari.channels.setChannelVar.assert_called_once_with(
            channelId='chan-1',
            variable='WAZO_SIP_CALL_ID',
            value='the-call-id',
            bypassStasis=True,
        )

    def test_add_sip_call_id_ignores_non_pjsip_channels(self):
        event = {'Channel': 'Local/s@wazo-record-00000001;1', 'Uniqueid': 'chan-1'}

        self.handler._add_sip_call_id(event)

        self.handler.ari.channels.get.assert_not_called()
        self.handler.ari.channels.setChannelVar.assert_not_called()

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

    def _given_bridge(self, *channels):
        bridge = Mock()
        bridge.json = {'channels': [channel.id for channel in channels]}
        self.handler.ari.bridges.get.return_value = bridge
        channels_by_id = {channel.id: channel for channel in channels}
        self.handler.ari.channels.get.side_effect = lambda channelId: channels_by_id[
            channelId
        ]
        self.services.conversation_direction_from_channels.return_value = 'internal'
        self.handler.ari.channels.getChannelVar.return_value = {'value': 'internal'}

    def test_relay_channel_created_skips_snoop_channels(self):
        event = {'Channel': 'Snoop/chan-1-00000001', 'Uniqueid': 'chan-2'}

        self.handler._relay_channel_created(event)

        self.handler.ari.channels.get.assert_not_called()
        self.handler.notifier.call_created.assert_not_called()

    def test_relay_channel_answered_skips_snoop_channels(self):
        event = {
            'ChannelStateDesc': 'Up',
            'Channel': 'Snoop/chan-1-00000001',
            'Uniqueid': 'chan-2',
        }

        self.handler._relay_channel_answered(event)

        self.services.set_answered_time.assert_not_called()
        self.handler.notifier.call_answered.assert_not_called()

    def test_relay_channel_entered_bridge_skips_snoop_channels(self):
        pjsip_channel = self._make_channel('chan-1', 'PJSIP/abc-00000001')
        self._given_bridge(
            pjsip_channel, self._make_channel('chan-2', 'Snoop/chan-1-00000001')
        )
        event = {
            'Uniqueid': 'chan-2',
            'BridgeUniqueid': 'bridge-1',
            'BridgeNumChannels': '2',
        }

        self.handler._relay_channel_entered_bridge(event)

        self.services.make_call_from_channel.assert_called_once_with(
            self.handler.ari, pjsip_channel
        )

    def test_relay_channel_left_bridge_skips_snoop_channels(self):
        pjsip_channel = self._make_channel('chan-1', 'PJSIP/abc-00000001')
        self._given_bridge(
            pjsip_channel, self._make_channel('chan-2', 'Snoop/chan-1-00000001')
        )
        event = {
            'Uniqueid': 'chan-3',
            'BridgeUniqueid': 'bridge-1',
            'BridgeNumChannels': '2',
        }

        self.handler._relay_channel_left_bridge(event)

        self.services.make_call_from_channel.assert_called_once_with(
            self.handler.ari, pjsip_channel
        )

    def _given_bridge_with_participants(self, *channels):
        bridge = Mock()
        bridge.json = {'channels': [channel.id for channel in channels]}
        self.handler.ari.bridges.get.return_value = bridge
        channels_by_id = {channel.id: channel for channel in channels}
        self.handler.ari.channels.get.side_effect = lambda channelId: channels_by_id[
            channelId
        ]
        self.services.conversation_direction_from_channels.return_value = 'internal'
        self.services.make_call_from_channel.side_effect = lambda ari, channel: Mock(
            id_=channel.id, direction='internal'
        )
        self.handler.notifier.call_updated.side_effect = [
            CallEventWithoutTenant('call_updated', call_id='chan-1'),
            None,
        ]

    def test_relay_channel_entered_bridge_continues_after_notifier_error(self):
        self._given_bridge_with_participants(
            self._make_channel('chan-1', 'PJSIP/abc-00000001'),
            self._make_channel('chan-2', 'PJSIP/def-00000002'),
        )
        event = {
            'Uniqueid': 'chan-2',
            'BridgeUniqueid': 'bridge-1',
            'BridgeNumChannels': '2',
        }

        self.handler._relay_channel_entered_bridge(event)

        assert_that(self.handler.notifier.call_updated.call_count, equal_to(2))

    def test_relay_channel_left_bridge_continues_after_notifier_error(self):
        self._given_bridge_with_participants(
            self._make_channel('chan-1', 'PJSIP/abc-00000001'),
            self._make_channel('chan-2', 'PJSIP/def-00000002'),
        )
        event = {
            'Uniqueid': 'chan-3',
            'BridgeUniqueid': 'bridge-1',
            'BridgeNumChannels': '2',
        }

        self.handler._relay_channel_left_bridge(event)

        assert_that(self.handler.notifier.call_updated.call_count, equal_to(2))

    def _bridge_entered_event(self):
        return {
            'Uniqueid': 'chan-2',
            'BridgeUniqueid': 'bridge-1',
            'BridgeNumChannels': '2',
        }

    def test_relay_bridge_participants_continues_after_a_participant_hung_up(self):
        self._given_bridge_with_participants(
            self._make_channel('chan-1', 'PJSIP/abc-00000001'),
            self._make_channel('chan-2', 'PJSIP/def-00000002'),
        )
        self.handler.notifier.call_updated.side_effect = None

        def make_call(ari, channel):
            if channel.id == 'chan-1':
                raise ARINotFound(Mock(), Mock())
            return Mock(id_=channel.id, direction='internal')

        self.services.make_call_from_channel.side_effect = make_call

        self.handler._relay_channel_entered_bridge(self._bridge_entered_event())

        self.handler.notifier.call_updated.assert_called_once()
        call = self.handler.notifier.call_updated.call_args.args[0]
        assert_that(call, has_properties(id_='chan-2'))

    def test_relay_bridge_participants_skips_a_participant_already_gone(self):
        self._given_bridge_with_participants(
            self._make_channel('chan-1', 'PJSIP/abc-00000001'),
            self._make_channel('chan-2', 'PJSIP/def-00000002'),
        )
        self.handler.notifier.call_updated.side_effect = None
        channels_get = self.handler.ari.channels.get.side_effect

        def get(channelId):
            if channelId == 'chan-1':
                raise ARINotFound(Mock(), Mock())
            return channels_get(channelId)

        self.handler.ari.channels.get.side_effect = get

        self.handler._relay_channel_entered_bridge(self._bridge_entered_event())

        self.handler.notifier.call_updated.assert_called_once()
        call = self.handler.notifier.call_updated.call_args.args[0]
        assert_that(call, has_properties(id_='chan-2'))

    @patch('wazo_calld.plugins.calls.bus_consume.set_channel_id_var_sync')
    def test_relay_bridge_participants_continues_after_direction_cache_error(
        self, set_var
    ):
        self._given_bridge_with_participants(
            self._make_channel('chan-1', 'PJSIP/abc-00000001'),
            self._make_channel('chan-2', 'PJSIP/def-00000002'),
        )
        self.handler.notifier.call_updated.side_effect = None
        self.services.make_call_from_channel.side_effect = lambda ari, channel: Mock(
            id_=channel.id, direction='outbound'
        )
        set_var.side_effect = [ARINotFound(Mock(), Mock()), None]

        self.handler._relay_channel_entered_bridge(self._bridge_entered_event())

        self.handler.notifier.call_updated.assert_called_once()
        call = self.handler.notifier.call_updated.call_args.args[0]
        assert_that(call, has_properties(id_='chan-2', direction='internal'))

    def _given_channel_variables(self, tenant_uuid='tenant-uuid'):
        self.handler.ari.channels.getChannelVar.return_value = {'value': tenant_uuid}

    def _ami_event(self, **fields):
        return {'Uniqueid': 'chan-1', 'Channel': 'PJSIP/abc-00000001', **fields}

    def _assert_partial_call_relayed(self, notifier_method):
        notifier_method.assert_called_once()
        call = notifier_method.call_args.args[0]
        assert_that(
            call,
            has_properties(
                id_='chan-1',
                channel_name='PJSIP/abc-00000001',
                tenant_uuid='tenant-uuid',
            ),
        )
        self.handler.ari.channels.get.assert_not_called()

    def test_relay_dtmf(self):
        self._given_channel_variables()

        self.handler._relay_dtmf(self._ami_event(Digit='1'))

        self._assert_partial_call_relayed(self.handler.notifier.call_dtmf)

    def test_channel_hold(self):
        self._given_channel_variables()

        self.handler._channel_hold(self._ami_event())

        self._assert_partial_call_relayed(self.handler.notifier.call_hold)

    def test_channel_unhold(self):
        self._given_channel_variables()

        self.handler._channel_unhold(self._ami_event())

        self._assert_partial_call_relayed(self.handler.notifier.call_resume)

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


class TestAttendedTransferEvent(TestCase):
    def setUp(self):
        self.ami = Mock()
        self.ari = Mock()
        self.recorder = Mock()
        self.handler = CallsBusEventHandler(
            self.ami,
            self.ari,
            Mock(),
            Mock(),
            Mock(),
            Mock(),
            Mock(),
            Mock(),
            Mock(),
            self.recorder,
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

    def test_failed_transfer_replays_and_records_nothing(self):
        self.handler._attended_transfer(self._transfer_event('Fail'))

        self.replay.assert_not_called()
        self.recorder.record_in_background.assert_not_called()

    def test_successful_transfer_replays_the_staying_channels(self):
        self.handler._attended_transfer(self._transfer_event('Success'))

        self.replay.assert_called_once_with(
            self.ari, self.ami, ['transferee-id', 'target-id']
        )

    def test_successful_transfer_records_in_the_background(self):
        event = self._transfer_event('Success')

        self.handler._attended_transfer(event)

        self.recorder.record_in_background.assert_called_once_with(event)
