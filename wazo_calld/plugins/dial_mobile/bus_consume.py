# Copyright 2022-2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

import logging

from wazo_calld.plugins.dial_mobile.services import DialMobileService

logger = logging.getLogger(__name__)


class EventHandler:
    def __init__(self, service):
        self._service: DialMobileService = service

    def subscribe(self, bus_consumer):
        bus_consumer.subscribe('DialEnd', self._on_dial_end)
        bus_consumer.subscribe('UserEvent', self._on_user_event)
        bus_consumer.subscribe(
            'auth_refresh_token_created', self._on_refresh_token_created
        )
        bus_consumer.subscribe(
            'auth_refresh_token_deleted', self._on_refresh_token_deleted
        )

    def _on_user_event(self, event):
        if event['UserEvent'] != 'Pushmobile':
            return

        user_uuid = event['WAZO_DST_UUID']
        video_enabled = event['WAZO_VIDEO_ENABLED'] == '1'
        ring_timeout = event['WAZO_RING_TIME']
        tenant_uuid = event.get('ChanVariable', {}).get('WAZO_TENANT_UUID')
        timestamp = event['WAZO_TIMESTAMP']

        logger.info(
            'Received push notification request for user %s from %s <%s>',
            user_uuid,
            event["CallerIDName"],
            event["CallerIDNum"],
        )

        self._service.send_push_notification(
            tenant_uuid,
            user_uuid,
            event["Uniqueid"],
            event['ChanVariable']['WAZO_SIP_CALL_ID'],
            event["CallerIDName"],
            event["CallerIDNum"],
            video_enabled,
            ring_timeout,
            event["Linkedid"],
            timestamp,
            mobile_fallback_enabled=event['WAZO_DST_MOBILE_FALLBACK_ENABLED'] == '1',
            mobile_phone_number=event['WAZO_DST_MOBILE_PHONE_NUMBER'],
            line_context=event['WAZO_DST_LINE_CONTEXT'],
        )

    def _on_refresh_token_created(self, event):
        if not event['mobile']:
            return

        self._service.on_mobile_refresh_token_created(event['user_uuid'])

    def _on_refresh_token_deleted(self, event):
        if not event['mobile']:
            return

        self._service.on_mobile_refresh_token_deleted(event['user_uuid'])

    def _on_dial_end(self, event):
        # Ignore dial_end if it's in an unrelated context
        if event['DestContext'] != 'wazo_wait_for_registration':
            return

        # Ignore dial_end if the call was answered, those are resolved by join_bridge
        if event['DialStatus'] == 'ANSWER':
            return

        # Internal state is keyed by the call's Linkedid.
        self._service.cancel_push_mobile(event['Linkedid'])
