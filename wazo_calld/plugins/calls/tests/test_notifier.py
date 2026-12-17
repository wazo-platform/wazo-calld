# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from unittest import TestCase
from unittest.mock import Mock

from hamcrest import assert_that, calling, has_key, has_properties, is_not, raises

from ..call import Call
from ..exceptions import CallEventWithoutTenant
from ..notifier import CallNotifier


class TestCallNotifier(TestCase):
    def setUp(self):
        self.bus = Mock()
        self.notifier = CallNotifier(self.bus)

    def _new_call(self, tenant_uuid='tenant-uuid'):
        call = Call('channel-id')
        call.channel_name = 'PJSIP/abcdef-00000001'
        call.tenant_uuid = tenant_uuid
        call.user_uuid = 'user-uuid'
        return call

    def _published_event(self):
        return self.bus.publish.call_args[0][0]

    def test_call_updated(self):
        self.notifier.call_updated(self._new_call())

        assert_that(
            self._published_event(),
            has_properties(name='call_updated', tenant_uuid='tenant-uuid'),
        )

    def test_call_updated_without_tenant_uuid(self):
        call = self._new_call(tenant_uuid=None)

        assert_that(
            calling(self.notifier.call_updated).with_args(call),
            raises(CallEventWithoutTenant, pattern='call_updated'),
        )
        self.bus.publish.assert_not_called()

    def test_call_updated_with_empty_tenant_uuid(self):
        call = self._new_call(tenant_uuid='')

        assert_that(
            calling(self.notifier.call_updated).with_args(call),
            raises(CallEventWithoutTenant),
        )
        self.bus.publish.assert_not_called()

    def test_call_dtmf_without_tenant_uuid(self):
        call = self._new_call(tenant_uuid=None)

        assert_that(
            calling(self.notifier.call_dtmf).with_args(call, '1'),
            raises(CallEventWithoutTenant, pattern='PJSIP/abcdef-00000001'),
        )
        self.bus.publish.assert_not_called()

    def test_call_ended_without_tenant_uuid(self):
        call = self._new_call(tenant_uuid=None)

        assert_that(
            calling(self.notifier.call_ended).with_args(call, 16),
            raises(CallEventWithoutTenant),
        )
        self.bus.publish.assert_not_called()

    def test_user_missed_call(self):
        payload = {'user_uuid': 'user-uuid', 'reason': 'declined'}

        self.notifier.user_missed_call(payload, 'tenant-uuid', 'user-uuid')

        event = self._published_event()
        assert_that(event, has_properties(tenant_uuid='tenant-uuid'))
        assert_that(event.content, is_not(has_key('tenant_uuid')))

    def test_user_missed_call_without_tenant_uuid(self):
        payload = {'user_uuid': 'user-uuid', 'reason': 'declined'}

        assert_that(
            calling(self.notifier.user_missed_call).with_args(
                payload, None, 'user-uuid'
            ),
            raises(CallEventWithoutTenant, pattern='user-uuid'),
        )
        self.bus.publish.assert_not_called()

    def test_user_missed_call_with_empty_tenant_uuid(self):
        payload = {'user_uuid': 'user-uuid', 'reason': 'declined'}

        assert_that(
            calling(self.notifier.user_missed_call).with_args(payload, '', 'user-uuid'),
            raises(CallEventWithoutTenant),
        )
        self.bus.publish.assert_not_called()
