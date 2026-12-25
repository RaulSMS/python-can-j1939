"""Sending PDU2 PGNs to a specific destination with RTS/CTS (issue #37)."""

import time

import pytest

from j1939.j1939_21 import J1939_21
from j1939.j1939_22 import J1939_22
from j1939.message_id import FrameFormat, MessageId
from j1939.parameter_group_number import ParameterGroupNumber
from test.helpers.feeder import Feeder

SENDER = 0x90
RECEIVER = 0x80
GLOBAL = ParameterGroupNumber.Address.GLOBAL


class _Node:
    def __init__(self, dll_class, address):
        self.sent = []
        self.received = []
        self.dll = dll_class(
            send_message=lambda can_id, ext, data, **kwargs: self.sent.append((can_id, list(data))),
            job_thread_wakeup=lambda: None,
            notify_subscribers=lambda *args: self.received.append(args),
            max_cmdt_packets=2,
            minimum_tp_rts_cts_dt_interval=None,
            minimum_tp_bam_dt_interval=None,
            ecu_is_message_acceptable=lambda dest: dest == address,
        )


def _send(node, pf, ps, data, **kwargs):
    return node.dll.send_pgn(0, pf, ps, 6, SENDER, data, 0, FrameFormat.FEFF, **kwargs)


def _exchange(a, b):
    """Pass frames between both nodes until neither has anything left to send."""
    destinations = set()
    idle = 0
    for _ in range(100):
        a.dll.async_job_thread(time.monotonic() + 0.001)
        b.dll.async_job_thread(time.monotonic() + 0.001)
        # a queued message is only started in the pass after the previous one ended
        idle = 0 if a.sent or b.sent else idle + 1
        if idle == 2:
            return destinations
        for source, target in ((a, b), (b, a)):
            frames, source.sent = source.sent, []
            for can_id, data in frames:
                destinations.add(MessageId(can_id=can_id).parameter_group_number & 0xFF)
                target.dll.notify(can_id, data, 0.0)
    pytest.fail("transfer did not finish")


@pytest.mark.parametrize("dll_class", [J1939_21, J1939_22])
@pytest.mark.parametrize(
    "pf, ps, kwargs, expected_pgn",
    [
        (0xFF, 0x02, {"dest_address": RECEIVER}, 0xFF02),  # PDU2 keeps its group extension
        (0xDF, RECEIVER, {}, 0xDF00),
        (0xDF, RECEIVER, {"dest_address": RECEIVER}, 0xDF00),
    ],
)
def test_transfer_to_specific_destination(dll_class, pf, ps, kwargs, expected_pgn):
    """The receiver gets the complete message, and nothing is broadcast."""
    sender, receiver = _Node(dll_class, SENDER), _Node(dll_class, RECEIVER)
    payload = [i % 256 for i in range(200)]

    assert _send(sender, pf, ps, list(payload), **kwargs) is True
    destinations = _exchange(sender, receiver)

    assert destinations == {SENDER, RECEIVER}
    assert len(receiver.received) == 1
    _, pgn, sa, dest, _, data = receiver.received[0]
    assert (pgn, sa, dest) == (expected_pgn, SENDER, RECEIVER)
    assert list(data) == payload
    assert not sender.dll._snd_buffer
    assert not receiver.dll._rcv_buffer


@pytest.mark.parametrize("dll_class", [J1939_21, J1939_22])
@pytest.mark.parametrize("kwargs", [{}, {"dest_address": None}, {"dest_address": GLOBAL}])
def test_pdu2_without_specific_destination_uses_bam(dll_class, kwargs):
    node = _Node(dll_class, SENDER)
    assert _send(node, 0xFF, 0x02, [0] * 200, **kwargs) is True

    (buffer,) = node.dll._snd_buffer.values()
    assert buffer["dest_address"] == GLOBAL
    assert buffer["pgn"] == 0xFF02
    assert MessageId(can_id=node.sent[0][0]).parameter_group_number & 0xFF == GLOBAL


@pytest.mark.parametrize("dll_class", [J1939_21, J1939_22])
@pytest.mark.parametrize(
    "pf, ps, dest_address",
    [
        (0xFF, 0x02, ParameterGroupNumber.Address.NULL),
        (0xFF, 0x02, -1),
        (0xFF, 0x02, 256),
        (0xDF, 0x80, 0x81),  # contradicts the destination in pdu_specific
        (0xDF, GLOBAL, 0x81),
    ],
)
def test_invalid_destination_is_rejected(dll_class, pf, ps, dest_address):
    node = _Node(dll_class, SENDER)
    with pytest.raises(ValueError):
        _send(node, pf, ps, [0] * 200, dest_address=dest_address)
    assert not node.sent
    assert not node.dll._snd_buffer


def test_short_pdu2_message_is_still_broadcast():
    node = _Node(J1939_21, SENDER)
    _send(node, 0xFF, 0x02, [1] * 8, dest_address=RECEIVER)
    assert node.sent == [(0x18FF0290, [1] * 8)]


def test_queued_message_keeps_its_destination():
    """A second message for a busy connection is sent once the first is done."""
    sender, receiver = _Node(J1939_21, SENDER), _Node(J1939_21, RECEIVER)
    _send(sender, 0xFF, 0x02, [1] * 20, dest_address=RECEIVER)
    _send(sender, 0xFF, 0x03, [2] * 20, dest_address=RECEIVER)

    assert _exchange(sender, receiver) == {SENDER, RECEIVER}
    assert [(m[1], list(m[5])) for m in receiver.received] == [
        (0xFF02, [1] * 20),
        (0xFF03, [2] * 20),
    ]


def test_ca_sends_pdu2_with_rts_cts(feeder):
    """The option is available on the CA, with the expected frames on the bus."""
    ca = feeder.accept_all_messages(device_address_preferred=SENDER, bypass_address_claim=True)
    feeder.can_messages = [
        (Feeder.MsgType.CANTX, 0x18EC8090, [16, 9, 0, 2, 1, 0x02, 0xFF, 0], 0.0),  # RTS
        (Feeder.MsgType.CANRX, 0x1CEC9080, [17, 1, 1, 255, 255, 0x02, 0xFF, 0], 0.0),  # CTS 1
        (Feeder.MsgType.CANTX, 0x1CEB8090, [1, 1, 2, 3, 4, 5, 6, 7], 0.0),  # DT 1
        (Feeder.MsgType.CANRX, 0x1CEC9080, [17, 1, 2, 255, 255, 0x02, 0xFF, 0], 0.0),  # CTS 2
        (Feeder.MsgType.CANTX, 0x1CEB8090, [2, 8, 9, 255, 255, 255, 255, 255], 0.0),  # DT 2
        (Feeder.MsgType.CANRX, 0x1CEC9080, [19, 9, 0, 2, 255, 0x02, 0xFF, 0], 0.0),  # EOM ACK
    ]
    acknowledged = []
    ca.subscribe(lambda priority, pgn, sa, timestamp, data: acknowledged.append((pgn, sa)))

    ca.send_pgn(0, 0xFF, 0x02, 6, [1, 2, 3, 4, 5, 6, 7, 8, 9], dest_address=RECEIVER)

    deadline = time.monotonic() + 3.0
    while not acknowledged and time.monotonic() < deadline:
        time.sleep(0.01)
    assert acknowledged == [(0xFF02, RECEIVER)]
    assert feeder.can_messages == []
