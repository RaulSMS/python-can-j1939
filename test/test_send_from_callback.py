"""Subscribers may send, or wait for a thread that sends, while they are called."""

import queue
import threading
import time

import pytest

import j1939

A = 0x80
B = 0x90
REQUEST_PGN = 0xDF00
REPLY_PGN = 0xDE00


class _Link:
    """Two ECUs, each one's frames delivered to the other."""

    def __init__(self, data_link_layer):
        self.a = j1939.ElectronicControlUnit(data_link_layer, send_message=self._send_to("b"))
        self.b = j1939.ElectronicControlUnit(data_link_layer, send_message=self._send_to("a"))

    def _send_to(self, target):
        def send(can_id, extended_id, data, fd_format=False):
            getattr(self, target).notify(can_id, list(data), time.time())
        return send

    def stop(self):
        # A deadlocked thread would block a plain stop() for good
        for ecu in (self.a, self.b):
            thread = threading.Thread(target=ecu.stop, daemon=True)
            thread.start()
            thread.join(timeout=5.0)


@pytest.fixture(params=["j1939-21", "j1939-22"])
def link(request):
    link = _Link(request.param)
    yield link
    link.stop()


def test_subscriber_replies_with_a_multi_packet_message(link):
    replies = queue.Queue()

    def reply(priority, pgn, sa, timestamp, data):
        if pgn == REQUEST_PGN:
            link.b.send_pgn(0, REPLY_PGN >> 8, sa, 6, B, data[::-1])

    link.a.subscribe(lambda priority, pgn, sa, timestamp, data: replies.put((pgn, data)), A)
    link.b.subscribe(reply, B)
    request = list(range(100))
    link.a.send_pgn(0, REQUEST_PGN >> 8, B, 6, A, request)

    while True:
        pgn, data = replies.get(timeout=2.0)
        if pgn == REPLY_PGN:  # the EOM_ACK of the request comes under its own PGN
            break
    assert data == request[::-1]


def test_subscriber_sends_the_next_message_on_the_acknowledgement(link):
    received = queue.Queue()
    second = [2] * 100
    remaining = [second]

    def on_acknowledged(priority, pgn, sa, timestamp, data):
        if remaining:
            link.a.send_pgn(0, REQUEST_PGN >> 8, B, 6, A, remaining.pop())

    link.a.subscribe(on_acknowledged, A)
    link.b.subscribe(lambda priority, pgn, sa, timestamp, data: received.put(data), B)
    link.a.send_pgn(0, REQUEST_PGN >> 8, B, 6, A, [1] * 100)

    assert received.get(timeout=2.0) == [1] * 100
    assert received.get(timeout=2.0) == second


def test_subscriber_may_wait_for_a_thread_that_sends(link):
    """A lock held around the subscriber would deadlock here even if it were reentrant."""
    sent = queue.Queue()

    def on_message(priority, pgn, sa, timestamp, data):
        thread = threading.Thread(
            target=link.b.send_pgn, args=(0, REPLY_PGN >> 8, A, 6, B, [3] * 100), daemon=True
        )
        thread.start()
        thread.join(timeout=2.0)
        sent.put(not thread.is_alive())

    link.a.subscribe(lambda *args: None, A)
    link.b.subscribe(on_message, B)
    link.a.send_pgn(0, REQUEST_PGN >> 8, B, 6, A, [1] * 100)

    assert sent.get(timeout=4.0)
