# Copyright 2016-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import threading
import time

from ari.exceptions import ARINotFound
from requests import HTTPError
from wazo_bus.collectd.channels import (
    ChannelCreatedCollectdEvent,
    ChannelEndedCollectdEvent,
)

from wazo_calld.plugin_helpers import ami, recording
from wazo_calld.plugin_helpers.ari_ import Channel, set_channel_id_var_sync
from wazo_calld.plugin_helpers.exceptions import (
    InvalidUserUUID,
    WazoAmidError,
    WazoConfdUnreachable,
)

from .call import Call
from .dnd_synchronizer import NOT_A_GROUP_MEMBER, group_member_interface
from .exceptions import NoSuchCall

logger = logging.getLogger(__name__)

DND_SYNCHRONIZATION_RETRY_DELAYS = (1, 2, 4, 8, 16, 32, 64, 128, 256)


def _uniqueid_order(uniqueid):
    # '1794995150.99' is older than '1794995150.184'
    seconds, sequence = uniqueid.split('.')
    return int(seconds), int(sequence)


class CallsBusEventHandler:
    def __init__(
        self,
        ami,
        ari,
        collectd,
        bus_publisher,
        services,
        xivo_uuid,
        dial_echo_manager,
        notifier,
        dnd_synchronizer,
    ):
        self.ami = ami
        self.ari = ari
        self.collectd = collectd
        self.bus_publisher = bus_publisher
        self.services = services
        self.xivo_uuid = xivo_uuid
        self.dial_echo_manager = dial_echo_manager
        self.notifier = notifier
        self.dnd_synchronizer = dnd_synchronizer

    def subscribe(self, bus_consumer):
        bus_consumer.subscribe('Newchannel', self._add_sip_call_id)
        bus_consumer.subscribe('Newchannel', self._relay_channel_created)
        bus_consumer.subscribe('Newchannel', self._collectd_channel_created)
        bus_consumer.subscribe('Newstate', self._relay_channel_updated)
        bus_consumer.subscribe('Newstate', self._relay_channel_answered)
        bus_consumer.subscribe('NewConnectedLine', self._relay_channel_updated)
        bus_consumer.subscribe('Hold', self._channel_hold)
        bus_consumer.subscribe('Unhold', self._channel_unhold)
        bus_consumer.subscribe('Hangup', self._collectd_channel_ended)
        bus_consumer.subscribe('UserEvent', self._relay_user_missed_call)
        bus_consumer.subscribe('UserEvent', self._set_dial_echo_result)
        bus_consumer.subscribe('DTMFEnd', self._relay_dtmf)
        bus_consumer.subscribe('BridgeEnter', self._relay_channel_entered_bridge)
        bus_consumer.subscribe('BridgeLeave', self._relay_channel_left_bridge)
        bus_consumer.subscribe('MixMonitorStart', self._mix_monitor_start)
        bus_consumer.subscribe('MixMonitorStop', self._mix_monitor_stop)
        bus_consumer.subscribe('AttendedTransfer', self._attended_transfer)
        bus_consumer.subscribe('Pickup', self._pickup_occurred)
        bus_consumer.subscribe(
            'users_services_dnd_updated', self._users_services_dnd_updated
        )
        bus_consumer.subscribe('FullyBooted', self._asterisk_fully_booted)

    def _add_sip_call_id(self, event):
        if not event['Channel'].startswith('PJSIP/'):
            return
        channel_id = event['Uniqueid']
        channel = Channel(channel_id, self.ari)
        sip_call_id = channel.sip_call_id_unsafe()
        if not sip_call_id:
            return

        try:
            self.ari.channels.setChannelVar(
                channelId=channel_id,
                variable='WAZO_SIP_CALL_ID',
                value=sip_call_id,
                bypassStasis=True,
            )
        except ARINotFound:
            logger.debug('channel %s not found', channel_id)

    def _get_call_from_event(self, event, action):
        channel_id = event['Uniqueid']
        if event['Channel'].startswith('Local/'):
            logger.debug('Ignoring local channel %s: %s', action, channel_id)
            return None
        logger.debug('Relaying to bus: channel %s %s', channel_id, action)
        try:
            channel = self.ari.channels.get(channelId=channel_id)
        except ARINotFound:
            logger.debug('channel %s not found', channel_id)
            return None
        call = self.services.make_call_from_channel(self.ari, channel)
        if call.is_autoprov:
            logger.debug(
                'ignoring event %s because this is a device in autoprov', event['Event']
            )
            return None
        return call, channel

    def _ensure_call_direction(self, call, channel):
        if self._call_direction_unknown(call):
            call.direction = self.services.conversation_direction_from_channels(
                self.ari, [channel.id]
            )
            self._set_conversation_direction_cache(channel.id, call.direction)

    def _relay_channel_created(self, event):
        result = self._get_call_from_event(event, 'created')
        if result is None:
            return
        call, channel = result
        self._ensure_call_direction(call, channel)
        self.notifier.call_created(call)

    def _collectd_channel_created(self, event):
        channel_id = event['Uniqueid']
        logger.debug('sending stat for new channel %s', channel_id)
        self.collectd.publish(ChannelCreatedCollectdEvent())

    def _relay_channel_updated(self, event):
        result = self._get_call_from_event(event, 'updated')
        if result is None:
            return
        call, _channel = result
        self.notifier.call_updated(call)

    def _relay_channel_answered(self, event):
        if event['ChannelStateDesc'] != 'Up':
            return
        if event['Channel'].startswith('Local/'):
            return
        channel_id = event['Uniqueid']
        try:
            self.services.set_answered_time(channel_id)
        except NoSuchCall:
            return
        result = self._get_call_from_event(event, 'answered')
        if result is None:
            return
        call, channel = result
        self._ensure_call_direction(call, channel)
        self.notifier.call_answered(call)

    def _collectd_channel_ended(self, event):
        channel_id = event['Uniqueid']
        logger.debug('sending stat for channel ended %s', channel_id)
        self.collectd.publish(ChannelEndedCollectdEvent())

    def _partial_call_from_channel_id(self, channel_id):
        channel = Channel(channel_id, self.ari)
        call = Call(channel.id)
        call.user_uuid = channel.user()
        call.tenant_uuid = channel.tenant_uuid()
        return call

    def _channel_hold(self, event):
        channel_id = event['Uniqueid']
        logger.debug('marking channel %s on hold', channel_id)
        ami.set_variable_ami(self.ami, channel_id, 'XIVO_ON_HOLD', '1')

        call = self._partial_call_from_channel_id(channel_id)
        self.notifier.call_hold(call)

    def _channel_unhold(self, event):
        channel_id = event['Uniqueid']
        logger.debug('marking channel %s not on hold', channel_id)
        ami.unset_variable_ami(self.ami, channel_id, 'XIVO_ON_HOLD')

        call = self._partial_call_from_channel_id(channel_id)
        self.notifier.call_resume(call)

    def _relay_user_missed_call(self, event):
        if event['UserEvent'] != 'user_missed_call':
            return

        logger.debug('Got UserEvent user_missed_call: %s', event)

        user_uuid = event['destination_user_uuid']
        tenant_uuid = event['ChanVariable']['WAZO_TENANT_UUID']
        reason = event['reason']

        # hangup_cause 3: no route to destination
        if reason == 'channel-unavailable' and event['hangup_cause'] == '3':
            reason = 'phone-unreachable'

        payload = {
            'user_uuid': user_uuid,
            'tenant_uuid': tenant_uuid,
            'caller_user_uuid': event['caller_user_uuid'] or None,
            'caller_id_name': event['caller_id_name'],
            'caller_id_number': event['caller_id_number'],
            'dialed_extension': event['entry_exten'],
            'conversation_id': event['conversation_id'],
            'reason': reason,
        }
        self.notifier.user_missed_call(payload)

    def _set_dial_echo_result(self, event):
        if event['UserEvent'] != 'dial_echo':
            return

        logger.debug('Got UserEvent dial_echo: %s', event)
        self.dial_echo_manager.set_dial_echo_result(
            event['wazo_dial_echo_request_id'], {'channel_id': event['channel_id']}
        )

    def _relay_dtmf(self, event):
        channel_id = event['Uniqueid']
        digit = event['Digit']
        logger.debug('Relaying to bus: channel %s DTMF digit %s', channel_id, digit)
        call = self._partial_call_from_channel_id(channel_id)
        self.notifier.call_dtmf(call, digit)

    def _set_conversation_direction_cache(self, channel_id, direction):
        set_channel_id_var_sync(
            self.ari,
            channel_id,
            'WAZO_CONVERSATION_DIRECTION',
            direction,
            bypass_stasis=True,
        )

    def _call_direction_unknown(self, call):
        return call.direction not in ('inbound', 'outbound', 'internal')

    def _relay_channel_entered_bridge(self, event):
        channel_id = event['Uniqueid']
        bridge_id = event['BridgeUniqueid']
        logger.debug(
            'Relaying to bus: channel %s entered bridge %s', channel_id, bridge_id
        )
        if int(event['BridgeNumChannels']) == 1:
            logger.debug(
                'ignoring channel %s entered bridge %s: channel is alone',
                channel_id,
                bridge_id,
            )
            return

        try:
            participant_channel_ids = self.ari.bridges.get(bridgeId=bridge_id).json[
                'channels'
            ]
        except ARINotFound:
            logger.debug('bridge %s not found', bridge_id)
            return

        participant_channels = []

        for participant_channel_id in participant_channel_ids:
            try:
                channel = self.ari.channels.get(channelId=participant_channel_id)
            except ARINotFound:
                logger.debug('channel %s not found', participant_channel_id)
                return
            participant_channels.append(channel)

        participant_channels = [
            ch
            for ch in participant_channels
            if not ch.json['name'].startswith('Local/')
        ]
        if not participant_channels:
            return

        call_direction = self.services.conversation_direction_from_channels(
            self.ari, [channel.id for channel in participant_channels]
        )
        for channel in participant_channels:
            call = self.services.make_call_from_channel(self.ari, channel)
            if call.direction != call_direction:
                self._set_conversation_direction_cache(channel.id, call_direction)
                call.direction = call_direction
            self.notifier.call_updated(call)

    def _relay_channel_left_bridge(self, event):
        channel_id = event['Uniqueid']
        bridge_id = event['BridgeUniqueid']
        channels_in_bridge = int(event['BridgeNumChannels'])
        if channels_in_bridge == 0:
            logger.debug(
                'ignoring channel %s left bridge %s: bridge is empty',
                channel_id,
                bridge_id,
            )
            return

        logger.debug(
            'Relaying to bus: channel %s left bridge %s', channel_id, bridge_id
        )

        try:
            participant_channel_ids = self.ari.bridges.get(bridgeId=bridge_id).json[
                'channels'
            ]
        except ARINotFound:
            logger.debug('bridge %s not found', bridge_id)
            return

        participant_channels = []
        for participant_channel_id in participant_channel_ids:
            try:
                channel = self.ari.channels.get(channelId=participant_channel_id)
            except ARINotFound:
                logger.debug('channel %s not found', participant_channel_id)
                return

            participant_channels.append(channel)

        participant_channels = [
            ch
            for ch in participant_channels
            if not ch.json['name'].startswith('Local/')
        ]
        if not participant_channels:
            return

        call_direction = self.services.conversation_direction_from_channels(
            self.ari, [channel.id for channel in participant_channels]
        )
        for channel in participant_channels:
            call = self.services.make_call_from_channel(self.ari, channel)
            if call.direction != call_direction:
                self._set_conversation_direction_cache(channel.id, call_direction)
                call.direction = call_direction
            self.notifier.call_updated(call)

    def _mix_monitor_start(self, event):
        channel_id = event['Uniqueid']

        if event['Channel'].startswith('Local/s@wazo-record-listening-channel'):
            logger.debug(
                'Ignoring mix monitor start for wazo-record-listening-channel: %s',
                channel_id,
            )
            return

        try:
            set_channel_id_var_sync(
                self.ari,
                channel_id,
                'WAZO_CALL_RECORD_ACTIVE',
                '1',
                bypass_stasis=True,
            )
        except ARINotFound:
            logger.debug('channel %s not found', channel_id)
            return
        self._relay_channel_updated(event)

        channel = self.ari.channels.get(channelId=channel_id)
        call = self.services.make_call_from_channel(self.ari, channel)
        has_been_paused = event['ChanVariable']['WAZO_RECORDING_PAUSED'] != '0'
        if has_been_paused:
            self.notifier.call_record_started(call)
        else:
            self.notifier.call_record_resumed(call)

    def _attended_transfer(self, event):
        if event.get('Result') != 'Success':
            return
        recording.announce_active_recordings(
            self.ari,
            self.ami,
            [
                event.get('TransfereeUniqueid'),
                event.get('TransferTargetUniqueid'),
            ],
        )
        try:
            self._record_after_attended_transfer(event)
        except (
            ARINotFound,
            InvalidUserUUID,
            WazoConfdUnreachable,
            HTTPError,
            WazoAmidError,
        ) as e:
            logger.error(
                'no recording started after the attended transfer of %s: %s',
                event.get('TransfereeUniqueid'),
                e,
            )

    def _record_after_attended_transfer(self, event):
        orig_variables = event.get('OrigTransfererChanVariable')
        second_variables = event.get('SecondTransfererChanVariable')
        if not isinstance(orig_variables, dict) or not isinstance(
            second_variables, dict
        ):
            logger.debug('attended transfer without the transferers variables')
            return

        # Each transferer is bridged with the party that stays on its call
        try:
            calls = sorted(
                [
                    (
                        event['OrigTransfererUniqueid'],
                        orig_variables,
                        event['TransfereeUniqueid'],
                    ),
                    (
                        event['SecondTransfererUniqueid'],
                        second_variables,
                        event['TransferTargetUniqueid'],
                    ),
                ],
                key=lambda call: _uniqueid_order(call[0]),
            )
        except (KeyError, ValueError):
            logger.debug('attended transfer without its channel ids: nothing to record')
            return
        (_, earlier_variables, earlier_party), (_, later_variables, later_party) = calls
        earlier = self.ari.channels.get(channelId=earlier_party)
        later = self.ari.channels.get(channelId=later_party)

        # The new user is the party of the latest call, the consultation
        if later.json['channelvars'].get('WAZO_USERUUID'):
            new_user, caller, caller_call_variables = later, earlier, earlier_variables
        elif earlier.json['channelvars'].get('WAZO_USERUUID'):
            new_user, caller, caller_call_variables = earlier, later, later_variables
        else:
            logger.debug('attended transfer to no user: nothing to record')
            return

        if caller_call_variables.get('WAZO_RECORDING_PAUSED') == '1':
            logger.debug('attended transfer of a paused recording: not restarted')
            return
        if any(
            channel.json['channelvars'].get('WAZO_CALL_RECORD_ACTIVE') == '1'
            for channel in (new_user, caller)
        ):
            return

        new_user_variables = new_user.json['channelvars']
        tenant_uuid = new_user_variables.get('WAZO_TENANT_UUID')
        if not tenant_uuid:
            logger.info('not recording channel %s: it has no tenant', new_user.id)
            return

        try:
            origin = self.ari.channels.getChannelVar(
                channelId=caller.id, variable='WAZO_CALLORIGIN'
            )['value']
        except ARINotFound:
            origin = 'intern'  # the dialplan's default

        if not self.services.user_records_incoming(
            new_user_variables['WAZO_USERUUID'],
            tenant_uuid,
            external=origin != 'intern',
        ):
            return

        logger.info('recording channel %s after an attended transfer', new_user.id)
        self.services.record_start_after_transfer(new_user.id)

    def _mix_monitor_stop(self, event):
        channel_id = event['Uniqueid']

        if event['Channel'].startswith('Local/s@wazo-record-listening-channel'):
            logger.debug(
                'Ignoring mix monitor stop for wazo-record-listening-channel: %s',
                channel_id,
            )
            return

        if not event['ChanVariable']['WAZO_RECORDING_PAUSED'] == '1':
            try:
                set_channel_id_var_sync(
                    self.ari,
                    channel_id,
                    'WAZO_CALL_RECORD_ACTIVE',
                    '0',
                    bypass_stasis=True,
                )
            except ARINotFound:
                logger.debug('channel %s not found', channel_id)
                return
        self._relay_channel_updated(event)

    def _pickup_occurred(self, event):
        logger.debug('Received Pickup event: %s', event)
        channel_id = event['Uniqueid']
        try:
            set_channel_id_var_sync(
                self.ari,
                channel_id,
                'WAZO_USERUUID',
                event['ChanVariable']['WAZO_USERUUID'],
                bypass_stasis=True,
            )
        except ARINotFound:
            logger.debug('channel %s not found', channel_id)
            return

    def _users_services_dnd_updated(self, event):
        user_uuid = event['user_uuid']
        enabled = event['enabled']
        try:
            if enabled:
                self.dnd_synchronizer.pause_member(user_uuid)
            else:
                self.dnd_synchronizer.unpause_member(user_uuid)
        except WazoAmidError as e:
            if e.details['original_error'] == NOT_A_GROUP_MEMBER:
                logger.debug(
                    '%s is not a member of any group. Not changing pause status',
                    group_member_interface(user_uuid),
                )
                return
            raise

    def _asterisk_fully_booted(self, event):
        logger.info('Asterisk fully booted, resynchronizing group DND state')
        self.run_dnd_synchronization()

    def run_dnd_synchronization(self):
        thread = threading.Thread(
            target=self._synchronize_dnd, name='group-dnd-synchronizer', daemon=True
        )
        thread.start()

    def _synchronize_dnd(self):
        retry_delays = iter(DND_SYNCHRONIZATION_RETRY_DELAYS)
        while True:
            try:
                self.dnd_synchronizer.synchronize()
                return
            except Exception as e:
                delay = next(retry_delays, None)
                if delay is None:
                    logger.exception('Failed to synchronize group DND state')
                    return
                logger.warning(
                    'Failed to synchronize group DND state: %s. Retrying in %ss',
                    e,
                    delay,
                )
                time.sleep(delay)
