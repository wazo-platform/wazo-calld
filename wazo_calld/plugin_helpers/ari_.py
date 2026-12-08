# Copyright 2015-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import logging
import time
from typing import Protocol, TypeVar

from ari.exceptions import ARINotFound, ARINotInStasis, ARIServerError

from .exceptions import BridgeNotFound, NotEnoughChannels, TooManyChannels

logger = logging.getLogger(__name__)

AUTO_ANSWER_VARIABLES = {
    # Aastra/Mitel need Alert-Info: info=alert-autoanswer
    # Polycom need Alert-Info: xivo-autoanswer
    # Snom need Alert-Info: <http://something>;info=alert-autoanswer;delay=0
    # Which models need the other headers is unknown
    'PJSIP_HEADER(add,Alert-Info)': '<http://wazo.community>;info=alert-autoanswer;delay=0;xivo-autoanswer',
    'PJSIP_HEADER(add,Answer-After)': '0',
    'PJSIP_HEADER(add,Answer-Mode)': 'Auto',
    'PJSIP_HEADER(add,Call-Info)': ';answer-after=0',
    'PJSIP_HEADER(add,P-Auto-answer)': 'normal',
}


def set_channel_var_sync(channel, var, value, bypass_stasis=False):
    # TODO remove this when Asterisk gets fixed to set var synchronously
    def get_value():
        try:
            return channel.getChannelVar(variable=var)['value']
        except ARINotFound as e:
            if e.original_error.response.reason == 'Variable Not Found':
                return None
            raise

    channel.setChannelVar(variable=var, value=value, bypassStasis=bypass_stasis)
    for _ in range(20):
        if get_value() == value:
            return

        logger.debug('waiting for a setvar to complete')
        time.sleep(0.01)

    raise Exception(f'failed to set channel variable {var}={value}')


def set_channel_id_var_sync(ari, channel_id, var, value, bypass_stasis=False):
    # TODO remove this when Asterisk gets fixed to set var synchronously
    def get_value():
        try:
            return ari.channels.getChannelVar(
                channelId=channel_id, variable=var, no_cache=True
            )['value']
        except ARINotFound as e:
            if e.original_error.response.reason == 'Variable Not Found':
                return None
            raise

    ari.channels.setChannelVar(
        channelId=channel_id,
        variable=var,
        value=value,
        bypassStasis=bypass_stasis,
    )
    for _ in range(20):
        if get_value() == value:
            return

        logger.debug('waiting for a setvar to complete')
        time.sleep(0.01)

    raise Exception(f'failed to set channel variable {var}={value}')


T = TypeVar('T')


class GlobalVariableAdapterProtocol(Protocol[T]):
    def get(self, variable: str, default: T | None = None) -> T:
        pass

    def set(self, variable: str, value: T) -> None:
        pass

    def unset(self, variable: str) -> None:
        pass


class GlobalVariableConstantAdapterProtocol(Protocol[T]):
    def get(self, default: T | None = None) -> T:
        pass

    def set(self, value: T) -> None:
        pass

    def unset(self) -> None:
        pass


class GlobalVariableAdapter(GlobalVariableAdapterProtocol[str]):
    def __init__(self, ari_client):
        self._ari = ari_client

    def get(self, variable, default=None):
        try:
            return self._ari.asterisk.getGlobalVar(variable=variable)['value']
        except ARINotFound:
            if default is None:
                raise KeyError(variable)
            return default

    def set(self, variable, value):
        self._ari.asterisk.setGlobalVar(variable=variable, value=value)

    def unset(self, variable):
        self._ari.asterisk.setGlobalVar(variable=f'GLOBAL_DELETE({variable})', value='')


JSON = str | int | float | bool | None | list['JSON'] | dict[str, 'JSON']


class GlobalVariableJsonAdapter(GlobalVariableAdapterProtocol[JSON]):
    def __init__(self, global_variables: GlobalVariableAdapterProtocol[str]):
        self._global_variables = global_variables

    def get(self, variable, default=None):
        value = self._global_variables.get(variable)
        if not value:
            if default is None:
                raise KeyError(variable)
            return default
        return json.loads(value)

    def set(self, variable, value):
        self._global_variables.set(variable, json.dumps(value))

    def unset(self, variable):
        self._global_variables.unset(variable)


class GlobalVariableNameDecorator(GlobalVariableAdapterProtocol[T]):
    def __init__(
        self,
        global_variables: GlobalVariableAdapterProtocol[T],
        variable_name_format: str,
    ):
        self._global_variables = global_variables
        self._format = variable_name_format

    def get(self, variable, default=None):
        return self._global_variables.get(self._format.format(variable), default)

    def set(self, variable, value):
        return self._global_variables.set(self._format.format(variable), value)

    def unset(self, variable):
        return self._global_variables.unset(self._format.format(variable))


class GlobalVariableConstantNameAdapter(GlobalVariableConstantAdapterProtocol[T]):
    def __init__(
        self, global_variables: GlobalVariableAdapterProtocol[T], variable_name: str
    ):
        self._global_variables = global_variables
        self._variable = variable_name

    def get(self, default=None):
        return self._global_variables.get(self._variable, default)

    def set(self, value):
        return self._global_variables.set(self._variable, value)

    def unset(self):
        return self._global_variables.unset(self._variable)


class Channel:
    def __init__(self, channel_id, ari, snapshot=None):
        self.id = channel_id
        self._ari = ari
        self._snapshot = snapshot

    def __str__(self):
        return self.id

    def asterisk_name(self):
        try:
            channel = self._ari.channels.get(channelId=self.id)
        except ARINotFound:
            return False

        return channel.json['name']

    def connected_channels(self, bridges=None, channels_by_id=None):
        if bridges is None:
            bridges = self._ari.bridges.list()
        channels_by_id = channels_by_id or {}
        channel_ids = set(
            sum(
                (
                    bridge.json['channels']
                    for bridge in bridges
                    if self.id in bridge.json['channels']
                ),
                list(),
            )
        )
        try:
            channel_ids.remove(self.id)
        except KeyError:
            pass
        return {
            Channel(channel_id, self._ari, snapshot=channels_by_id.get(channel_id))
            for channel_id in channel_ids
        }

    def conversation_id(self):
        try:
            linkedid = self.get_var('CHANNEL(linkedid)')
        except ARINotFound:
            return None
        return linkedid

    def bridge(self):
        for bridge in self._ari.bridges.list():
            if self.id in bridge.json['channels']:
                return BridgeSnapshot(bridge.json, self._ari)
        raise BridgeNotFound()

    def only_connected_channel(self):
        connected_channels = self.connected_channels()
        if len(connected_channels) > 1:
            raise TooManyChannels(channel.id for channel in connected_channels)
        try:
            channel_id = connected_channels.pop().id
        except KeyError:
            raise NotEnoughChannels()
        return Channel(channel_id, self._ari)

    def user(self, default=None):
        if self.is_local():
            try:
                uuid = self.get_var('WAZO_DEREFERENCED_USERUUID')
            except ARINotFound:
                return default
            return uuid

        try:
            uuid = self.get_var('WAZO_USERUUID')
            return uuid
        except ARINotFound:
            return default

    def tenant_uuid(self, default=None):
        try:
            tenant_uuid = self.get_var('WAZO_TENANT_UUID')
        except ARINotFound:
            return default
        return tenant_uuid

    def exists(self):
        try:
            self._ari.channels.get(channelId=self.id)
            return True
        except ARINotFound:
            return False

    def is_local(self):
        if self._snapshot is not None:
            return self._snapshot['name'].startswith('Local/')

        try:
            channel = self._ari.channels.get(channelId=self.id)
        except ARINotFound:
            return False

        return channel.json['name'].startswith('Local/')

    def is_caller(self):
        try:
            user_outgoing_call = self.get_var('WAZO_USER_OUTGOING_CALL')
            return user_outgoing_call == 'true'
        except ARINotFound:
            pass

        try:
            direction = self.get_var('WAZO_CHANNEL_DIRECTION')
            return direction == 'to-wazo'
        except ARINotFound:
            pass

        return False

    def is_in_stasis(self):
        try:
            self._ari.channels.setChannelVar(
                channelId=self.id, variable='WAZO_TEST_STASIS'
            )
            return True
        except ARINotInStasis:
            return False

    def is_sip(self):
        try:
            return self.get_var('CHANNEL(channeltype)') == 'PJSIP'
        except ARINotFound:
            return False

    def dialed_extension(self):
        try:
            return self.get_var('WAZO_ENTRY_EXTEN')
        except ARINotFound:
            if self._snapshot is not None:
                return self._snapshot['dialplan']['exten']
            try:
                channel = self._ari.channels.get(channelId=self.id)
                return channel.json['dialplan']['exten']
            except ARINotFound:
                return

    def on_hold(self):
        try:
            on_hold = self.get_var('XIVO_ON_HOLD')
            return on_hold == '1'
        except ARINotFound:
            return False

    def muted(self):
        try:
            muted = self.get_var('WAZO_CALL_MUTED')
            return muted == '1'
        except ARINotFound:
            return False

    def parked(self):
        try:
            parked = self.get_var('WAZO_CALL_PARKED')
            return parked == '1'
        except ARINotFound:
            return False

    def is_progress(self):
        try:
            progress = self.get_var('WAZO_CALL_PROGRESS')
            return progress == '1'
        except ARINotFound:
            return False

    def is_group_auto_recorded(self):
        try:
            return self.get_var('SHARED(WAZO_RECORD_GROUP_CALLEE)') == '1'
        except (ARINotFound, ARINotInStasis):
            return False
        except ARIServerError as e:
            # SHARED() reads fail with a 500 "Unable to read provided function" when
            # the channel has no shared variable store yet: treat it as unset.
            if e.original_message == 'Unable to read provided function':
                return False
            raise

    def is_queue_auto_recorded(self):
        try:
            return self.get_var('SHARED(WAZO_RECORD_QUEUE_CALLEE)') == '1'
        except (ARINotFound, ARINotInStasis):
            return False
        except ARIServerError as e:
            if e.original_message == 'Unable to read provided function':
                return False
            raise

    def sip_call_id(self):
        if not self.is_sip():
            return
        return self.sip_call_id_unsafe()

    def sip_call_id_unsafe(self):
        '''This method expects a SIP channel'''
        # NOTE(clanglois): The channel snapshot protocol_id is the SIP Call-ID.
        # CHANNEL(pjsip, call-id) is a costlier read path
        # which is vulnerable to priority inversion in asterisk scheduling
        # https://github.com/asterisk/asterisk/issues/2280
        snapshot = self._snapshot
        if snapshot is None:
            try:
                snapshot = self._ari.channels.get(channelId=self.id).json
            except ARINotFound:
                return
        protocol_id = snapshot.get('protocol_id')
        if protocol_id:
            return protocol_id

        # fallback path for unlikely case of first snapshot without protocol_id defined yet
        logger.debug('channel %s has no protocol_id yet, reading pjsip', self.id)
        try:
            return self.get_var('CHANNEL(pjsip,call-id)')
        except ARINotFound:
            return

    def line_id(self):
        try:
            return int(self.get_var('WAZO_LINE_ID'))
        except ARINotFound:
            return
        except ValueError:
            logger.error(
                'Channel %s: Malformed WAZO_LINE_ID=%s',
                self.id,
                self.get_var('WAZO_LINE_ID'),
            )
            return

    def wait_until_in_stasis(self, retry=20, delay=0.1):
        for _ in range(retry):
            if self.is_in_stasis():
                return
            time.sleep(delay)

        raise Exception('call failed to enter stasis')

    def switchboard_timeout(self):
        try:
            timeout_str = self.get_var('WAZO_SWITCHBOARD_TIMEOUT')
        except ARINotFound:
            return
        if not timeout_str:
            return
        try:
            return int(timeout_str)
        except ValueError:
            logger.error('Ignoring invalid switchboard timeout "%s"', timeout_str)
            return

    def switchboard_noanswer_fallback_action(self):
        try:
            return self.get_var('WAZO_SWITCHBOARD_FALLBACK_NOANSWER_ACTION')
        except ARINotFound:
            return

    def get_var(self, var):
        # Variables listed in the ari.conf channelvars option are embedded in
        # every channel snapshot; unset ones are embedded as ''. The live API
        # answers 404 for unset variables, so an empty snapshot value raises
        # ARINotFound to keep both read paths indistinguishable to callers.
        if self._snapshot is not None:
            channelvars = self._snapshot.get('channelvars') or {}
            if var in channelvars:
                value = channelvars[var]
                if value:
                    return value
                logger.debug(
                    'variable %s is not set in snapshot of channel %s', var, self.id
                )
                raise ARINotFound(self._ari, None)
        return self._ari.channels.getChannelVar(channelId=self.id, variable=var)[
            'value'
        ]


class Bridge:
    def __init__(self, bridge_id, ari):
        self.id = bridge_id
        self._ari = ari
        self.global_variables = GlobalVariableNameDecorator(
            GlobalVariableAdapter(self._ari),
            f'WAZO_BRIDGE_{self.id}_VARIABLE_{{}}',
        )

    def has_lone_channel(self):
        try:
            bridge = self._ari.bridges.get(bridgeId=self.id)
        except ARINotFound:
            return False

        return len(bridge.json['channels']) == 1

    def is_empty(self):
        try:
            bridge = self._ari.bridges.get(bridgeId=self.id)
        except ARINotFound:
            return False

        return len(bridge.json['channels']) == 0

    def hangup_all(self):
        try:
            bridge = self._ari.bridges.get(bridgeId=self.id)
        except ARINotFound:
            return

        for channel_id in bridge.json['channels']:
            try:
                self._ari.channels.hangup(channelId=channel_id)
            except ARINotFound:
                pass

    def valid_user_uuids(self):
        try:
            bridge = self._ari.bridges.get(bridgeId=self.id)
        except ARINotFound:
            return set()

        return {
            Channel(channel_id, self._ari).user()
            for channel_id in bridge.json['channels']
        }

    def exists(self):
        try:
            self._ari.bridges.get(bridgeId=self.id)
        except ARINotFound:
            return False
        return True


class BridgeSnapshot(Bridge):
    def __init__(self, snapshot, ari):
        self._snapshot = snapshot
        super().__init__(snapshot['id'], ari)

    def valid_user_uuids(self):
        return {
            Channel(channel_id, self._ari).user()
            for channel_id in self._snapshot['channels']
        }

    def has_only_channel_ids(self, *channel_ids):
        return set(self._snapshot['channels']) == set(channel_ids)

    def channel_ids(self):
        return self._snapshot['channels']
