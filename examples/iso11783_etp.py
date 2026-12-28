"""Send a message longer than 1785 bytes with the ISO 11783-3 Extended Transport Protocol.

Both ends run here on python-can's virtual bus, so no hardware is needed. On a
real bus each end is its own node; pass the arguments of your interface to
can.Bus() instead.
"""

import threading

import can

import j1939

SENDER_ADDR = 0x03
RECEIVER_ADDR = 0x01
PDU_FORMAT = 0xDF  # any PDU1 PGN: ETP is destination specific
SIZE = 5000

received = threading.Event()


def make_node(address, identity_number, **ecu_arguments):
    """Create an ECU with one ControllerApplication on the virtual bus."""
    bus = can.Bus(interface='virtual', channel='etp_example')
    ecu = j1939.ElectronicControlUnit(bus=bus, **ecu_arguments)
    ecu.connect()
    name = j1939.Name(
        arbitrary_address_capable=0,
        industry_group=j1939.Name.IndustryGroup.Industrial,
        manufacturer_code=666,
        identity_number=identity_number,
    )
    ca = j1939.ControllerApplication(name, address, bypass_address_claim=True)
    ecu.add_ca(controller_application=ca)
    return bus, ecu, ca


def on_message(priority, pgn, sa, timestamp, data):
    """Called once with the whole message, like for any other PGN."""
    print(f"received PGN {pgn} from {hex(sa)}, {len(data)} bytes")
    received.set()


def main():
    sender_bus, sender_ecu, sender = make_node(SENDER_ADDR, 1)
    # max_etp_cmdt_packets is the number of packets the receiver asks for at a time
    receiver_bus, receiver_ecu, receiver = make_node(RECEIVER_ADDR, 2, max_etp_cmdt_packets=64)
    receiver.subscribe(on_message)

    # send_pgn() returns at once; the transfer runs in the background
    sender.send_pgn(0, PDU_FORMAT, RECEIVER_ADDR, 6, bytes(SIZE))
    print(f"sending {SIZE} bytes")
    received.wait(timeout=10)

    for bus, ecu in ((sender_bus, sender_ecu), (receiver_bus, receiver_ecu)):
        ecu.disconnect()
        ecu.stop()
        bus.shutdown()


if __name__ == '__main__':
    main()
