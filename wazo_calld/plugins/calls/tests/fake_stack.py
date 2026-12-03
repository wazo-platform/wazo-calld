# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from unittest.mock import Mock

from ari.exceptions import ARINotFound
from requests import RequestException


def ari_not_found():
    return ARINotFound(Mock(), Mock(response=Mock(reason='Variable Not Found')))


class FakeChannel:
    def __init__(self, ari, channel_id, channelvars, variables):
        self._ari = ari
        self.id = channel_id
        self.json = {'name': f'PJSIP/{channel_id}', 'channelvars': channelvars}
        self.variables = variables

    def getChannelVar(self, variable):
        return self._ari.channels.getChannelVar(channelId=self.id, variable=variable)


class FakeChannels:
    def __init__(self, log):
        self._log = log
        self.channels = {}

    def add(self, channel):
        self.channels[channel.id] = channel

    def get(self, channelId):
        try:
            return self.channels[channelId]
        except KeyError:
            raise ari_not_found()

    def getChannelVar(self, channelId, variable, no_cache=False):
        channel = self.get(channelId)
        try:
            return {'value': channel.variables[variable]}
        except KeyError:
            raise ari_not_found()

    def setChannelVar(self, channelId, variable, value, bypassStasis=False):
        self._log.append(('setvar', channelId, variable, value))
        self.get(channelId).variables[variable] = value


class FakeAri:
    """ARI channels with their variables; every write lands in `log`."""

    def __init__(self, log):
        self.channels = FakeChannels(log)

    def add_channel(self, channel_id, channelvars, variables=None):
        channel = FakeChannel(self, channel_id, channelvars, dict(variables or {}))
        self.channels.add(channel)
        return channel


class FakeAmid:
    """An amid client logging each action; `failing` actions raise."""

    host = 'localhost'
    port = 9491
    timeout = 10

    def __init__(self, log):
        self._log = log
        self.failing = set()

    def action(self, name, parameters):
        if name in self.failing:
            raise RequestException(f'{name} failed')
        self._log.append(('action', name, parameters))
        return []

    def actions(self, name):
        return [entry[2] for entry in self._log if entry[:2] == ('action', name)]
