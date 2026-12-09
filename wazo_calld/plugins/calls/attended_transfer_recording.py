# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import logging
import threading

from ari.exceptions import ARINotFound

from wazo_calld.plugin_helpers.confd import User
from wazo_calld.plugin_helpers.exceptions import InvalidUserUUID

logger = logging.getLogger(__name__)

EXTERNAL_CALL_DIRECTIONS = ('inbound', 'outbound')


def _creation_order(uniqueid):
    return int(uniqueid.rsplit('.', 1)[1])


class AttendedTransferRecorder:
    def __init__(self, ari, confd, calls_service):
        self._ari = ari
        self._confd = confd
        self._calls_service = calls_service

    def record_in_background(self, event):
        thread = threading.Thread(
            target=self._record_logging_errors,
            args=(event,),
            name='attended-transfer-recording',
            daemon=True,
        )
        thread.start()

    def _record_logging_errors(self, event):
        try:
            self.record(event)
        except (ARINotFound, InvalidUserUUID) as e:
            logger.info(
                'no recording started after the attended transfer of %s: %s',
                event.get('TransfereeUniqueid'),
                e,
            )
        except Exception:
            logger.exception(
                'no recording started after the attended transfer of %s',
                event.get('TransfereeUniqueid'),
            )

    def record(self, event):
        try:
            orig_created = _creation_order(event['OrigTransfererUniqueid'])
            second_created = _creation_order(event['SecondTransfererUniqueid'])
            orig_call = (
                event['TransfereeUniqueid'],
                event['OrigTransfererChanVariable'],
            )
            second_call = (
                event['TransferTargetUniqueid'],
                event['SecondTransfererChanVariable'],
            )
        except (KeyError, IndexError, ValueError):
            logger.debug(
                'attended transfer without its channel ids or variables: '
                'nothing to record'
            )
            return

        if orig_created < second_created:
            earlier_call, later_call = orig_call, second_call
        else:
            earlier_call, later_call = second_call, orig_call
        earlier_party, earlier_variables = earlier_call
        later_party, later_variables = later_call
        earlier = self._ari.channels.get(channelId=earlier_party)
        later = self._ari.channels.get(channelId=later_party)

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

        direction = caller.json['channelvars'].get('WAZO_CALL_DIRECTION')
        user = User(new_user_variables['WAZO_USERUUID'], self._confd, tenant_uuid)
        if not user.records_incoming(external=direction in EXTERNAL_CALL_DIRECTIONS):
            return

        logger.info('recording channel %s after an attended transfer', new_user.id)
        self._calls_service.start_recording(new_user)
