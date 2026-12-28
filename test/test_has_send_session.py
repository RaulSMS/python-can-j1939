"""has_send_session tells while a multi-packet message is being sent or queued."""

import time

import pytest

import j1939

LOCAL = 0x80
PEER = 0x90
GLOBAL = j1939.ParameterGroupNumber.Address.GLOBAL


@pytest.fixture()
def make_ecu():
    ecus = []

    def make(data_link_layer):
        ecu = j1939.ElectronicControlUnit(
            data_link_layer, send_message=lambda *args, **kwargs: None, minimum_tp_bam_dt_interval=0.01
        )
        ecu.subscribe(lambda *args: None, LOCAL)
        ecus.append(ecu)
        return ecu

    yield make
    for ecu in ecus:
        ecu.stop()


def wait_until_ended(ecu, dest, timeout=1.0):
    deadline = time.monotonic() + timeout
    while ecu.has_send_session(LOCAL, dest) and time.monotonic() < deadline:
        time.sleep(0.005)
    return not ecu.has_send_session(LOCAL, dest)


def abort_tp(ecu, sa=PEER):
    if isinstance(ecu.j1939_dll, j1939.j1939_22.J1939_22):
        ecu.notify(0x1C4D0000 | (LOCAL << 8) | sa, [15] + [0xFF] * 7 + [2, 0, 0xDF, 0], 0.0)
    else:
        ecu.notify(0x1CEC0000 | (LOCAL << 8) | sa, [255, 2, 0xFF, 0xFF, 0xFF, 0, 0xDF, 0], 0.0)


@pytest.mark.parametrize("data_link_layer", ["j1939-21", "j1939-22"])
def test_open_until_the_receiver_aborts(make_ecu, data_link_layer):
    ecu = make_ecu(data_link_layer)
    assert not ecu.has_send_session(LOCAL, PEER)
    ecu.send_pgn(0, 0xDF, PEER, 6, LOCAL, [1] * 100)
    assert ecu.has_send_session(LOCAL, PEER)
    assert not ecu.has_send_session(LOCAL, PEER + 1)
    assert not ecu.has_send_session(LOCAL, GLOBAL)
    abort_tp(ecu)
    assert wait_until_ended(ecu, PEER)


@pytest.mark.parametrize("data_link_layer", ["j1939-21", "j1939-22"])
def test_open_until_a_broadcast_is_sent(make_ecu, data_link_layer):
    ecu = make_ecu(data_link_layer)
    ecu.send_pgn(0, 0xFE, 0xB0, 6, LOCAL, [1] * 100)
    assert ecu.has_send_session(LOCAL, GLOBAL)
    assert wait_until_ended(ecu, GLOBAL)


def test_a_queued_message_counts(make_ecu):
    ecu = make_ecu("j1939-21")
    for _ in range(2):
        ecu.send_pgn(0, 0xDF, PEER, 6, LOCAL, [1] * 100)
    abort_tp(ecu)
    assert not wait_until_ended(ecu, PEER, timeout=0.2)
    abort_tp(ecu)
    assert wait_until_ended(ecu, PEER)


def test_etp(make_ecu):
    ecu = make_ecu("j1939-21")
    ecu.send_pgn(0, 0xDF, PEER, 6, LOCAL, [1] * 2000)
    assert ecu.has_send_session(LOCAL, PEER)
    ecu.notify(0x1CC80000 | (LOCAL << 8) | PEER, [255, 2, 0xFF, 0xFF, 0xFF, 0, 0xDF, 0], 0.0)
    assert wait_until_ended(ecu, PEER)
