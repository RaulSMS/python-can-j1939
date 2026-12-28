"""The feeder fails the test for a mismatch seen on a background thread."""

import pytest

from test.helpers.feeder import Feeder

FRAME = [1, 2, 3, 4, 5, 6, 7, 8]


def test_wrong_frame_fails(feeder):
    feeder.can_messages = [(Feeder.MsgType.CANTX, 0x18FEB201, FRAME, 0.0)]
    with pytest.raises(AssertionError, match="was expected"):
        feeder.send((Feeder.MsgType.PDU, 0xFEB2, FRAME[::-1]), 1, 0xB2)


def test_unexpected_frame_fails(feeder):
    with pytest.raises(AssertionError, match="unexpected message"):
        feeder.send((Feeder.MsgType.PDU, 0xFEB2, FRAME), 1, 0xB2)


def test_wrong_pdu_fails(feeder):
    feeder.can_messages = [(Feeder.MsgType.CANRX, 0x00FEB201, FRAME, 0.0)]
    feeder.pdus = [(Feeder.MsgType.PDU, 0xFEB2, FRAME[::-1])]
    with pytest.raises(AssertionError, match="was expected"):
        feeder.receive()
