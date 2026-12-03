# Copyright 2023-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import threading
from unittest import TestCase
from unittest.mock import Mock, patch

import requests
from hamcrest import (
    anything,
    assert_that,
    calling,
    contains_exactly,
    contains_string,
    equal_to,
    has_entries,
    has_item,
    has_length,
    not_,
    raises,
)

from wazo_calld.plugin_helpers import recording
from wazo_calld.plugin_helpers.exceptions import WazoAmidError

from ..bus_consume import CallsBusEventHandler
from ..exceptions import NoSuchCall
from ..services import CallsService
from . import attended_transfer_events as events
from .fake_stack import FakeAmid, FakeAri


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


USER_A = 'be067536-92ce-4466-965a-9956f3dc8b86'
USER_B = 'af34aca6-c9a3-4a10-b539-6119026f7a89'
TENANT = '24926f04-5e9a-40ac-8653-411e24f988ef'
DIRECT_USER_EVENT = events.with_chan_variables(
    events.DIRECT_USER_AS_RECEIVED, events.DIRECT_USER_CHAN_VARIABLES
)
CALL_GROUP_EVENT = events.with_chan_variables(
    events.CALL_GROUP_AS_RECEIVED, events.CALL_GROUP_CHAN_VARIABLES
)


def _swap_prefixes(event, first, second):
    swapped = {}
    for key, value in event.items():
        if key.startswith(first):
            key = second + key[len(first) :]
        elif key.startswith(second):
            key = first + key[len(second) :]
        swapped[key] = value
    return swapped


class TestAttendedTransferRecording(TestCase):
    def setUp(self):
        self.log: list = []
        self.ari = FakeAri(self.log)
        self.amid = FakeAmid(self.log)
        self.confd = Mock()
        self.services = CallsService(
            self.amid, Mock(), self.ari, self.confd, Mock(), Mock(), Mock()
        )
        self.handler = CallsBusEventHandler(
            self.amid,
            self.ari,
            Mock(),
            Mock(),
            self.services,
            Mock(),
            Mock(),
            Mock(),
            Mock(),
        )
        real_replay = recording.announce_active_recordings

        def replay(ari, amid, channel_ids):
            self.log.append(('replay', list(channel_ids)))
            real_replay(ari, amid, channel_ids)

        patcher = patch.object(
            recording, 'announce_active_recordings', side_effect=replay
        )
        self.replay = patcher.start()
        self.addCleanup(patcher.stop)
        self.user_settings(internal=False, external=True)

    def user_settings(self, internal, external):
        self.confd.users.get.return_value = {
            'uuid': USER_B,
            'call_record_incoming_internal_enabled': internal,
            'call_record_incoming_external_enabled': external,
        }

    def add_channels(self, new_user_id, caller_id, origin='extern'):
        new_user = self.ari.add_channel(
            new_user_id,
            {
                'WAZO_USERUUID': USER_B,
                'WAZO_TENANT_UUID': TENANT,
                'WAZO_CALL_RECORD_ACTIVE': '',
            },
        )
        caller_variables = {'WAZO_CALLORIGIN': origin} if origin else {}
        caller = self.ari.add_channel(
            caller_id,
            {
                'WAZO_USERUUID': '',
                'WAZO_TENANT_UUID': TENANT,
                'WAZO_CALL_RECORD_ACTIVE': '',
            },
            caller_variables,
        )
        return new_user, caller

    def assert_one_recording_on(self, channel_id):
        recording_uuid = self.ari.channels.get(channel_id).variables[
            'WAZO_RECORDING_UUID'
        ]
        file_ = f'/var/lib/wazo/sounds/tenants/{TENANT}/monitor/{recording_uuid}.wav'
        assert_that(
            self.log,
            contains_exactly(
                contains_exactly('replay', anything()),
                ('setvar', channel_id, 'WAZO_RECORDING_UUID', recording_uuid),
                ('action', 'MixMonitor', {'Channel': channel_id, 'File': file_}),
                contains_exactly(
                    'action',
                    'Originate',
                    has_entries(Variable=f'WAZO_PLAYBACK_CHANNEL={channel_id}'),
                ),
            ),
        )

    def assert_nothing_started(self):
        assert_that(self.amid.actions('MixMonitor'), equal_to([]))
        assert_that([entry for entry in self.log if entry[0] == 'setvar'], equal_to([]))
        self.replay.assert_called_once()

    def test_direct_user_event_records_user_b(self):
        self.add_channels('1794995150.185', '1794995132.180')

        self.handler._attended_transfer(DIRECT_USER_EVENT)

        self.assert_one_recording_on('1794995150.185')
        self.confd.users.get.assert_called_once_with(USER_B, tenant_uuid=TENANT)

    def test_call_group_event_records_user_b(self):
        self.add_channels('1794997240.229', '1794997221.215')

        self.handler._attended_transfer(CALL_GROUP_EVENT)

        self.assert_one_recording_on('1794997240.229')

    def test_replay_runs_once_before_the_start_with_todays_arguments(self):
        self.add_channels('1794995150.185', '1794995132.180')

        self.handler._attended_transfer(DIRECT_USER_EVENT)

        self.replay.assert_called_once_with(
            self.ari, self.amid, ['1794995150.185', '1794995132.180']
        )
        assert_that(self.log[0][0], equal_to('replay'))

    def test_swapped_transferers_and_parties_record_user_b(self):
        event = _swap_prefixes(DIRECT_USER_EVENT, 'OrigTransferer', 'SecondTransferer')
        event = _swap_prefixes(event, 'Transferee', 'TransferTarget')
        assert_that(event['TransferTargetUniqueid'], equal_to('1794995150.185'))
        self.add_channels('1794995150.185', '1794995132.180')

        self.handler._attended_transfer(event)

        self.assert_one_recording_on('1794995150.185')

    def test_swapped_transferer_ages_record_user_b(self):
        event = dict(
            DIRECT_USER_EVENT,
            OrigTransfererUniqueid='1794995133.181',
            SecondTransfererUniqueid='1794995150.184',
        )
        self.add_channels('1794995150.185', '1794995132.180')

        self.handler._attended_transfer(event)

        self.assert_one_recording_on('1794995150.185')

    def test_transferer_ages_compare_as_integers(self):
        # both parties are users: only the age of each call decides
        event = dict(DIRECT_USER_EVENT, SecondTransfererUniqueid='1794995150.99')
        _, caller = self.add_channels(
            '1794995150.185', '1794995132.180', origin='intern'
        )
        caller.json['channelvars']['WAZO_USERUUID'] = USER_A
        self.user_settings(internal=True, external=False)

        self.handler._attended_transfer(event)

        self.assert_one_recording_on('1794995150.185')

    def test_no_user_on_either_staying_channel_starts_nothing(self):
        new_user, _ = self.add_channels('1794995150.185', '1794995132.180')
        new_user.json['channelvars']['WAZO_USERUUID'] = ''

        self.handler._attended_transfer(DIRECT_USER_EVENT)

        self.assert_nothing_started()
        self.confd.users.get.assert_not_called()

    def _origin_case(self, origin, internal, external):
        self.add_channels('1794995150.185', '1794995132.180', origin=origin)
        self.user_settings(internal=internal, external=external)
        self.handler._attended_transfer(DIRECT_USER_EVENT)
        return len(self.amid.actions('MixMonitor'))

    def test_extern_caller_external_setting_on_records(self):
        assert_that(self._origin_case('extern', False, True), equal_to(1))

    def test_extern_caller_internal_setting_on_starts_nothing(self):
        assert_that(self._origin_case('extern', True, False), equal_to(0))

    def test_intern_caller_internal_setting_on_records(self):
        assert_that(self._origin_case('intern', True, False), equal_to(1))

    def test_intern_caller_external_setting_on_starts_nothing(self):
        assert_that(self._origin_case('intern', False, True), equal_to(0))

    def test_unset_origin_internal_setting_on_records(self):
        assert_that(self._origin_case(None, True, False), equal_to(1))

    def test_unset_origin_external_setting_on_starts_nothing(self):
        assert_that(self._origin_case(None, False, True), equal_to(0))

    def test_failed_transfer_starts_nothing_and_replays_nothing(self):
        self.add_channels('1794995150.185', '1794995132.180')

        self.handler._attended_transfer(dict(DIRECT_USER_EVENT, Result='Fail'))

        assert_that(self.log, equal_to([]))

    def test_paused_caller_call_starts_nothing(self):
        self.add_channels('1794995150.185', '1794995132.180')
        chan_variables = dict(
            DIRECT_USER_EVENT['SecondTransfererChanVariable'],
            WAZO_RECORDING_PAUSED='1',
        )
        event = dict(DIRECT_USER_EVENT, SecondTransfererChanVariable=chan_variables)

        self.handler._attended_transfer(event)

        self.assert_nothing_started()
        self.confd.users.get.assert_not_called()

    def test_paused_consultation_call_still_records(self):
        self.add_channels('1794995150.185', '1794995132.180')
        chan_variables = dict(
            DIRECT_USER_EVENT['OrigTransfererChanVariable'],
            WAZO_RECORDING_PAUSED='1',
        )
        event = dict(DIRECT_USER_EVENT, OrigTransfererChanVariable=chan_variables)

        self.handler._attended_transfer(event)

        self.assert_one_recording_on('1794995150.185')

    def _swapped_ages_event(self, paused_header):
        event = dict(
            DIRECT_USER_EVENT,
            OrigTransfererUniqueid='1794995133.181',
            SecondTransfererUniqueid='1794995150.184',
        )
        event[paused_header] = dict(event[paused_header], WAZO_RECORDING_PAUSED='1')
        return event

    def test_paused_caller_call_with_swapped_ages_starts_nothing(self):
        # the caller's call is now the later one: its transferer is Second
        self.add_channels('1794995150.185', '1794995132.180')

        self.handler._attended_transfer(
            self._swapped_ages_event('SecondTransfererChanVariable')
        )

        self.assert_nothing_started()
        self.confd.users.get.assert_not_called()

    def test_paused_consultation_call_with_swapped_ages_still_records(self):
        self.add_channels('1794995150.185', '1794995132.180')

        self.handler._attended_transfer(
            self._swapped_ages_event('OrigTransfererChanVariable')
        )

        self.assert_one_recording_on('1794995150.185')

    def test_new_user_channel_without_user_uuid_starts_nothing(self):
        new_user, _ = self.add_channels('1794995150.185', '1794995132.180')
        del new_user.json['channelvars']['WAZO_USERUUID']

        self.handler._attended_transfer(DIRECT_USER_EVENT)

        self.assert_nothing_started()

    def test_new_user_already_recording_starts_nothing(self):
        new_user, _ = self.add_channels('1794995150.185', '1794995132.180')
        new_user.json['channelvars']['WAZO_CALL_RECORD_ACTIVE'] = '1'

        self.handler._attended_transfer(DIRECT_USER_EVENT)

        self.assert_nothing_started()
        assert_that(self.amid.actions('Originate'), has_length(1))

    def test_caller_already_recording_starts_nothing(self):
        _, caller = self.add_channels('1794995150.185', '1794995132.180')
        caller.json['channelvars']['WAZO_CALL_RECORD_ACTIVE'] = '1'

        self.handler._attended_transfer(DIRECT_USER_EVENT)

        self.assert_nothing_started()
        assert_that(self.amid.actions('Originate'), has_length(1))

    def test_new_user_channel_gone_starts_nothing(self):
        self.add_channels('1794995150.185', '1794995132.180')
        del self.ari.channels.channels['1794995150.185']

        self.handler._attended_transfer(DIRECT_USER_EVENT)

        self.assert_nothing_started()

    def test_caller_channel_gone_starts_nothing(self):
        self.add_channels('1794995150.185', '1794995132.180')
        del self.ari.channels.channels['1794995132.180']

        self.handler._attended_transfer(DIRECT_USER_EVENT)

        self.assert_nothing_started()

    def test_confd_not_found_starts_nothing(self):
        self.add_channels('1794995150.185', '1794995132.180')
        response = Mock(status_code=404)
        self.confd.users.get.side_effect = requests.HTTPError(response=response)

        self.handler._attended_transfer(DIRECT_USER_EVENT)

        self.assert_nothing_started()

    def test_confd_unreachable_starts_nothing(self):
        self.add_channels('1794995150.185', '1794995132.180')
        self.confd.users.get.side_effect = requests.ConnectionError

        self.handler._attended_transfer(DIRECT_USER_EVENT)

        self.assert_nothing_started()

    def test_confd_server_error_starts_nothing(self):
        self.add_channels('1794995150.185', '1794995132.180')
        response = Mock(status_code=500)
        self.confd.users.get.side_effect = requests.HTTPError(response=response)

        self.handler._attended_transfer(DIRECT_USER_EVENT)

        self.assert_nothing_started()

    def test_new_user_without_tenant_reads_no_confd(self):
        new_user, _ = self.add_channels('1794995150.185', '1794995132.180')
        new_user.json['channelvars']['WAZO_TENANT_UUID'] = ''

        self.handler._attended_transfer(DIRECT_USER_EVENT)

        self.assert_nothing_started()
        self.confd.users.get.assert_not_called()

    def test_failed_mix_monitor_is_logged(self):
        self.add_channels('1794995150.185', '1794995132.180')
        self.amid.failing.add('MixMonitor')

        with self.assertLogs('wazo_calld.plugins.calls.bus_consume', 'ERROR') as logs:
            self.handler._attended_transfer(DIRECT_USER_EVENT)

        assert_that(logs.output, has_item(contains_string('1794995150.185')))
        assert_that(self.amid.actions('Originate'), equal_to([]))

    def test_event_from_an_older_amid_starts_nothing(self):
        self.add_channels('1794995150.185', '1794995132.180')

        self.handler._attended_transfer(events.DIRECT_USER_AS_RECEIVED)

        self.assert_nothing_started()
        self.confd.users.get.assert_not_called()

    def test_one_transferer_variables_as_text_starts_nothing(self):
        self.add_channels('1794995150.185', '1794995132.180')
        as_received = events.DIRECT_USER_AS_RECEIVED
        for header in ('OrigTransfererChanVariable', 'SecondTransfererChanVariable'):
            self.log.clear()
            self.replay.reset_mock()
            event = dict(DIRECT_USER_EVENT, **{header: as_received[header]})

            self.handler._attended_transfer(event)

            self.assert_nothing_started()
            self.confd.users.get.assert_not_called()

    def test_event_without_a_channel_id_starts_nothing(self):
        self.add_channels('1794995150.185', '1794995132.180')
        headers = (
            'OrigTransfererUniqueid',
            'TransfereeUniqueid',
            'SecondTransfererUniqueid',
            'TransferTargetUniqueid',
        )
        for header in headers:
            self.log.clear()
            self.replay.reset_mock()
            event = {k: v for k, v in DIRECT_USER_EVENT.items() if k != header}

            self.handler._attended_transfer(event)

            self.assert_nothing_started()
            self.confd.users.get.assert_not_called()

    def test_event_with_a_malformed_transferer_id_starts_nothing(self):
        self.add_channels('1794995150.185', '1794995132.180')
        for malformed in ('', '1794995150', '1794995150.x'):
            self.log.clear()
            self.replay.reset_mock()
            event = dict(DIRECT_USER_EVENT, SecondTransfererUniqueid=malformed)

            self.handler._attended_transfer(event)

            self.assert_nothing_started()
            self.confd.users.get.assert_not_called()
