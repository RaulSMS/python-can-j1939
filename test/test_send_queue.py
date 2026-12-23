"""Queueing of J1939-21 multi-packet messages while their connection is busy."""

import time

import pytest

import j1939
from j1939.j1939_21 import J1939_21
from j1939.message_id import FrameFormat

SENDER = 0x90


def _make_dll(sent):
    return J1939_21(
        send_message=lambda can_id, ext, data, **kwargs: sent.append((can_id, list(data))),
        job_thread_wakeup=lambda: None,
        notify_subscribers=lambda *args: None,
        max_cmdt_packets=1,
        minimum_tp_rts_cts_dt_interval=None,
        minimum_tp_bam_dt_interval=0.001,
        ecu_is_message_acceptable=lambda dest: True,
    )


def _send(dll, pf, ps, data):
    return dll.send_pgn(0, pf, ps, 6, SENDER, data, 0, FrameFormat.FEFF)


def _run(dll, passes=100):
    for _ in range(passes):
        dll.async_job_thread(time.monotonic() + 0.01)


def _announced(sent):
    """Low PGN byte and size of all BAM announcements."""
    return [(data[5], data[1]) for can_id, data in sent if can_id == 0x18ECFF90]


def test_all_queued_messages_are_sent_in_order():
    """Messages for a busy connection must not replace each other."""
    sent = []
    dll = _make_dll(sent)
    for n in range(1, 6):
        assert _send(dll, 0xFE, n, [n] * (10 + n)) is True

    _run(dll)

    assert _announced(sent) == [(n, 10 + n) for n in range(1, 6)]
    assert not dll._snd_que
    assert not dll._snd_buffer


def test_new_message_does_not_overtake_queued_ones():
    sent = []
    dll = _make_dll(sent)
    _send(dll, 0xFE, 1, [1] * 10)
    _send(dll, 0xFE, 2, [2] * 10)
    # the connection is free, but the job thread did not start message 2 yet
    dll._snd_buffer.clear()
    _send(dll, 0xFE, 3, [3] * 10)

    _run(dll)

    assert [ps for ps, _ in _announced(sent)] == [1, 2, 3]


def test_queued_message_does_not_wait_for_other_connections():
    """A stalled RTS/CTS session must not hold back queued broadcasts."""
    sent = []
    dll = _make_dll(sent)
    _send(dll, 0xDF, 0x20, [0] * 10)  # RTS, the receiver never answers
    _send(dll, 0xFE, 1, [1] * 10)
    _send(dll, 0xFE, 2, [2] * 10)

    _run(dll, passes=10)

    assert [ps for ps, _ in _announced(sent)] == [1, 2]
    assert len(dll._snd_buffer) == 1


def test_queued_data_is_independent_of_the_callers_list():
    sent = []
    dll = _make_dll(sent)
    _send(dll, 0xFE, 1, [1] * 10)
    data = [2] * 14
    _send(dll, 0xFE, 2, data)
    data[:] = [9] * 14

    _run(dll)

    assert [d for _, d in sent if d[1:] == [2] * 7] == [[1] + [2] * 7, [2] + [2] * 7]


def test_message_is_rejected_when_the_queue_is_full(monkeypatch):
    monkeypatch.setattr(J1939_21, "MAX_QUEUED_MESSAGES", 2)
    sent = []
    dll = _make_dll(sent)
    assert [_send(dll, 0xFE, n, [n] * 10) for n in range(1, 5)] == [True, True, True, False]

    _run(dll)

    assert [ps for ps, _ in _announced(sent)] == [1, 2, 3]


def test_failing_message_does_not_block_the_queue():
    """A message that cannot be sent is dropped instead of being retried forever."""
    sent = []
    dll = _make_dll(sent)
    for n in (1, 2, 3):
        _send(dll, 0xFE, n, [n] * 10)
    put, failed = dll._put_multi_msg, []

    def fail_once(**kwargs):
        if not failed:
            failed.append(kwargs["pgn"].value)
            raise RuntimeError("Not connected to CAN bus")
        put(**kwargs)

    dll._put_multi_msg = fail_once
    with pytest.raises(RuntimeError):
        _run(dll)
    _run(dll)

    assert failed == [0xFE02]
    assert [ps for ps, _ in _announced(sent)] == [1, 3]


def test_ecu_sends_queued_message_without_delay():
    """The protocol thread must not sleep while a message is waiting."""
    sent = []
    ecu = j1939.ElectronicControlUnit(
        send_message=lambda can_id, ext, data, fd_format=False: sent.append((can_id, list(data)))
    )
    try:
        for n in (1, 2, 3):
            ecu.send_pgn(0, 0xFE, n, 6, SENDER, [n] * 10)
        deadline = time.monotonic() + 3.0  # used to take 5s per queued message
        while len(_announced(sent)) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        ecu.stop()
    assert [ps for ps, _ in _announced(sent)] == [1, 2, 3]
