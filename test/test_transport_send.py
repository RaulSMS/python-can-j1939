"""Sending multi-packet messages with both data link layers, frame by frame."""

import queue
import time

import pytest

import j1939
from j1939.j1939_21 import J1939_21
from j1939.j1939_22 import J1939_22
from j1939.message_id import FrameFormat

LOCAL = 0x90
PEER = 0x80
PF = 0xDF


class _Sender:
    """A data link layer whose job is run by hand and whose sent frames are kept."""

    def __init__(self, dll_class):
        self.sent = []
        self.dll = dll_class(
            send_message=lambda can_id, ext, data, **kwargs: self.sent.append(list(data)),
            job_thread_wakeup=lambda: None,
            notify_subscribers=lambda *args: None,
            max_cmdt_packets=255,
            minimum_tp_rts_cts_dt_interval=None,
            minimum_tp_bam_dt_interval=0.0,
            ecu_is_message_acceptable=lambda dest: dest == LOCAL,
        )

    def send(self, data, dest=PEER):
        return self.dll.send_pgn(0, PF, dest, 6, LOCAL, data, 0, FrameFormat.FEFF)

    def receive_cts(self, num_packets, next_packet):
        if isinstance(self.dll, J1939_21):
            can_id = 0x1CEC0000 | (LOCAL << 8) | PEER
            data = [17, num_packets, next_packet, 0xFF, 0xFF, 0x00, PF, 0x00]
        else:
            can_id = 0x1C4D0000 | (LOCAL << 8) | PEER
            data = [1, 0xFF, 0xFF, 0xFF, next_packet, 0, 0, num_packets, 0, 0x00, PF, 0x00]
        self.dll.notify(can_id, data, 0.0)

    def run(self, after=0.0, passes=1):
        """Run the job as if `after` seconds had passed; return the frames it sent."""
        self.sent.clear()
        for _ in range(passes):
            self.dll.async_job_thread(time.monotonic() + after)
        return list(self.sent)


@pytest.mark.parametrize("dll_class", [J1939_21, J1939_22])
def test_hold_keeps_the_connection_open_for_t4(dll_class):
    """The receiver repeats a hold every Th, so the originator has to wait longer than that."""
    node = _Sender(dll_class)
    node.send([1] * 100)
    node.receive_cts(0, 1)

    assert node.run(after=dll_class.Timeout.Th + 0.1) == []
    assert node.dll._snd_buffer

    assert len(node.run(after=dll_class.Timeout.T4 + 0.1)) == 1  # abort
    assert not node.dll._snd_buffer


@pytest.mark.parametrize("dll_class", [J1939_21, J1939_22])
@pytest.mark.parametrize("dest", [PEER, 0xFF])
@pytest.mark.parametrize("size", [5, 20, 100])
@pytest.mark.parametrize("data_type", [bytes, bytearray])
def test_bytes_are_sent_like_a_list(dll_class, dest, size, data_type):
    def frames(data):
        node = _Sender(dll_class)
        assert node.send(data, dest)
        sent = list(node.sent)
        if dest == PEER and node.dll._snd_buffer:
            node.receive_cts(255, 1)
        return sent + node.run(after=0.001, passes=30)

    data = list(range(size))
    assert frames(data_type(data)) == frames(data)


def test_j1939_22_aborted_send_frees_its_session_number():
    """J1939-22 has 8 RTS/CTS session numbers; an abort must not use one up."""
    node = _Sender(J1939_22)
    for _ in range(9):
        assert node.send([1] * 100)
        session = node.sent[-1][0] >> 4
        abort = [15 | (session << 4)] + [0xFF] * 7 + [2, 0x00, PF, 0x00]
        node.dll.notify(0x1C4D0000 | (LOCAL << 8) | PEER, abort, 0.0)
        node.run()
        assert not node.dll._snd_buffer


def test_queued_message_starts_as_soon_as_the_connection_is_aborted():
    sent = queue.Queue()
    ecu = j1939.ElectronicControlUnit(
        send_message=lambda can_id, ext, data, fd_format=False: sent.put(list(data))
    )
    try:
        ecu.subscribe(lambda *args: None, LOCAL)
        for size in (100, 50):
            assert ecu.send_pgn(0, PF, PEER, 6, LOCAL, [1] * size)
        assert sent.get(timeout=1.0)[:2] == [16, 100]
        time.sleep(0.1)  # let the protocol thread go to sleep until T3
        ecu.notify(0x1CEC0000 | (LOCAL << 8) | PEER, [255, 2, 0xFF, 0xFF, 0xFF, 0x00, PF, 0x00], 0.0)
        assert sent.get(timeout=0.5)[:2] == [16, 50]
    finally:
        ecu.stop()
