# Copyright 2026 The Wazo Authors  (see the AUTHORS file)
# SPDX-License-Identifier: GPL-3.0-or-later

from unittest import TestCase
from unittest.mock import Mock, patch

from ari.exceptions import ARINotFound, ARIServerError
from hamcrest import assert_that, calling, not_, raises

from ..attended_transfer_recording import AttendedTransferRecorder
from . import attended_transfer_events as events

DIRECT_USER_EVENT = events.with_chan_variables(
    events.DIRECT_USER_AS_RECEIVED, events.DIRECT_USER_CHAN_VARIABLES
)


class TestAttendedTransferRecorder(TestCase):
    def setUp(self):
        self.ari = Mock()
        self.calls_service = Mock()
        self.recorder = AttendedTransferRecorder(self.ari, Mock(), self.calls_service)

    def assert_nothing_started(self):
        self.ari.channels.get.assert_not_called()
        self.calls_service.start_recording.assert_not_called()

    def test_event_without_a_channel_id_or_variables_starts_nothing(self):
        headers = (
            'OrigTransfererUniqueid',
            'TransfereeUniqueid',
            'SecondTransfererUniqueid',
            'TransferTargetUniqueid',
            'OrigTransfererChanVariable',
            'SecondTransfererChanVariable',
        )
        for header in headers:
            event = {k: v for k, v in DIRECT_USER_EVENT.items() if k != header}

            self.recorder.record(event)

            self.assert_nothing_started()

    def test_event_with_a_malformed_transferer_id_starts_nothing(self):
        for malformed in ('', '1700000150', '1700000150.x'):
            event = dict(DIRECT_USER_EVENT, SecondTransfererUniqueid=malformed)

            self.recorder.record(event)

            self.assert_nothing_started()

    def test_errors_in_the_background_are_logged(self):
        for error in (ARINotFound(Mock(), Mock()), ARIServerError(Mock(), Mock())):
            with patch.object(self.recorder, 'record', side_effect=error):
                assert_that(
                    calling(self.recorder._record_logging_errors).with_args(
                        DIRECT_USER_EVENT
                    ),
                    not_(raises(Exception)),
                )
