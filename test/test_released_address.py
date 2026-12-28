"""Transport sessions end silently when a CA releases their address."""

import time

import pytest

import j1939

LOCAL = 0x80
PEER = 0x90
NEW = 0x64


class _Station:
    """An ECU with one CA at LOCAL, whose sent frames are kept."""

    def __init__(self, data_link_layer):
        self.fd = data_link_layer == "j1939-22"
        self.sent = []
        self.ecu = j1939.ElectronicControlUnit(
            data_link_layer,
            send_message=lambda can_id, ext, data, fd_format=False: self.sent.append((can_id, list(data))),
        )
        self.ca = self.ecu.add_ca(
            controller_application=j1939.ControllerApplication(self.name(10), LOCAL, bypass_address_claim=True)
        )

    @staticmethod
    def name(identity_number):
        return j1939.Name(arbitrary_address_capable=1, manufacturer_code=666, identity_number=identity_number)

    def open_sessions(self):
        """One send to PEER waiting for a CTS, and one receive from it waiting for data."""
        assert self.ca.send_pgn(0, 0xDF, PEER, 6, [1] * 100)
        if self.fd:
            self.ecu.notify(0x1C4D0000 | (LOCAL << 8) | PEER, [0, 100, 0, 0, 2, 0, 0, 1, 0, 0, 0xDE, 0], 0.0)
        else:
            self.ecu.notify(0x1CEC0000 | (LOCAL << 8) | PEER, [16, 100, 0, 15, 1, 0, 0xDE, 0], 0.0)
        time.sleep(0.1)
        dll = self.ecu.j1939_dll
        assert len(dll._snd_buffer) == 1 and len(dll._rcv_buffer) == 1

    def lose_address(self):
        self.ecu.notify(0x18EEFF00 | LOCAL, list(self.name(1).bytes), 0.0)
        time.sleep(0.1)

    def frames_from(self, address):
        return [frame for frame in self.sent if frame[0] & 0xFF == address]


@pytest.fixture(params=["j1939-21", "j1939-22"])
def station(request):
    station = _Station(request.param)
    yield station
    station.ecu.stop()


@pytest.mark.parametrize("release", [_Station.lose_address, lambda station: station.ca.change_address(NEW)],
                         ids=["lost", "changed"])
def test_sessions_of_released_address_are_dropped(station, release):
    station.open_sessions()
    station.sent.clear()

    release(station)

    assert not station.ecu.j1939_dll._snd_buffer
    assert not station.ecu.j1939_dll._rcv_buffer
    time.sleep(1.4)  # longer than any session timeout
    assert station.frames_from(LOCAL) == []


def test_queued_messages_of_released_address_are_dropped():
    station = _Station("j1939-21")
    try:
        station.open_sessions()
        assert station.ca.send_pgn(0, 0xDF, PEER, 6, [2] * 100)
        assert station.ecu.j1939_dll._snd_que
        station.lose_address()
        assert not station.ecu.j1939_dll._snd_que
    finally:
        station.ecu.stop()


def test_sessions_survive_a_contender_that_loses(station):
    station.open_sessions()
    station.ecu.notify(0x18EEFF00 | LOCAL, list(station.name(20).bytes), 0.0)
    time.sleep(0.1)
    assert station.ecu.j1939_dll._snd_buffer
    assert station.ecu.j1939_dll._rcv_buffer


def test_j1939_22_session_numbers_are_free_again():
    """J1939-22 has 8 RTS/CTS session numbers; a dropped session returns its own."""
    station = _Station("j1939-22")
    try:
        for address in (NEW, LOCAL) * 5:
            assert station.ca.send_pgn(0, 0xDF, PEER, 6, [1] * 100)
            station.ca.change_address(address)
    finally:
        station.ecu.stop()
