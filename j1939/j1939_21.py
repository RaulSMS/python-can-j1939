import logging
import threading
import time
from collections import deque

from .iso11783_etp import ISO11783_ETP
from .message_id import MessageId
from .parameter_group_number import ParameterGroupNumber

logger = logging.getLogger(__name__)

class J1939_21:
    # Multi-packet messages that may wait for a busy connection, per connection
    MAX_QUEUED_MESSAGES = 100

    # Longest message TP can carry (SAE J1939-21 / ISO 11783-3 6.10)
    TP_MAX_MESSAGE_SIZE = 1785

    class ConnectionMode:
        RTS = 16
        CTS = 17
        EOM_ACK = 19
        BAM = 32
        ABORT = 255

    class ConnectionAbortReason:
        BUSY = 1        # Already  in  one  or  more  connection  managed  sessions  and  cannot  support another
        RESOURCES = 2   # System  resources  were  needed  for  another  task  so  this  connection  managed session was terminated
        TIMEOUT = 3     # A timeout occured
        # 4..250 Reserved by SAE
        CTS_WHILE_DT = 4  # according AUTOSAR: CTS messages received when data transfer is in progress
        # 251..255 Per J1939/71 definitions - but there are none?

    class Timeout:
        """Timeouts according SAE J1939/21"""
        Tr = 0.200 # Response Time
        Th = 0.500 # Holding Time
        T1 = 0.750
        T2 = 1.250
        T3 = 1.250
        T4 = 1.050
        # timeout for multi packet broadcast messages 50..200ms
        Tb = 0.050

    class SendBufferState:
        WAITING_CTS             = 0 # waiting for CTS
        SENDING_IN_CTS          = 1 # sending packages (temporary state)
        SENDING_BM              = 2 # sending broadcast packages
        TRANSMISSION_FINISHED   = 3 # finished, remove buffer

    def __init__(self, send_message, job_thread_wakeup, notify_subscribers, max_cmdt_packets, minimum_tp_rts_cts_dt_interval, minimum_tp_bam_dt_interval, ecu_is_message_acceptable, max_etp_cmdt_packets=ISO11783_ETP.DEFAULT_MAX_CTS_PACKETS):
        # Receive buffers
        self._rcv_buffer = {}
        # Send buffers
        self._snd_buffer = {}
        # Messages waiting until their connection is free: {buffer_hash: deque of _put_multi_msg arguments}
        self._snd_que = {}

        # List of ControllerApplication
        self._cas = []
        self._cas_lock = threading.RLock()

        # set minimum time between two tp-rts/cts messages
        self._minimum_tp_rts_cts_dt_interval = minimum_tp_rts_cts_dt_interval

        # set minimum time between two tp-bam messages
        if minimum_tp_bam_dt_interval is None:
            self._minimum_tp_bam_dt_interval = self.Timeout.Tb
        else:
            self._minimum_tp_bam_dt_interval = minimum_tp_bam_dt_interval

        # number of packets that can be sent/received with CMDT (Connection Mode Data Transfer)
        self._max_cmdt_packets = max_cmdt_packets

        # Lock protecting _rcv_buffer and _snd_buffer — accessed from both the
        # Notifier thread (notify/process_tp_*) and the protocol job thread (async_job_thread).
        # Subscribers and CAs are called without it: they may send, or wait for
        # a thread that does.
        self._buffer_lock = threading.Lock()

        self.__job_thread_wakeup = job_thread_wakeup
        self.__send_message = send_message
        self.__notify_subscribers = notify_subscribers
        self.__ecu_is_message_acceptable = ecu_is_message_acceptable

        # Destination specific messages longer than TP can carry
        self.etp = ISO11783_ETP(
            send_message=send_message,
            job_thread_wakeup=job_thread_wakeup,
            max_cmdt_packets=max_etp_cmdt_packets,
            minimum_dt_interval=minimum_tp_rts_cts_dt_interval,
            tp_receiving=lambda src_address, dest_address: self._buffer_hash(src_address, dest_address) in self._rcv_buffer,
        )

    def add_ca(self, ca):
        with self._cas_lock:
            self._cas.append(ca)

    def _cas_snapshot(self):
        with self._cas_lock:
            return list(self._cas)

    def remove_ca(self, device_address):
        with self._cas_lock:
            for ca in self._cas:
                if device_address == ca._device_address_preferred:
                    self._cas.remove(ca)
                    return ca
        return None

    def _buffer_hash(self, src_address, dest_address):
        """Calcluates a hash value for the given address pair

        :param src_address:
            The Source-Address the connection should bound to.
        :param dest_address:
            The Destination-Address the connection should bound to.

        :return:
            The calculated hash value.

        :rtype: int
        """
        return ((src_address & 0xFF) << 8) | (dest_address & 0xFF)

    def _is_sending(self, buffer_hash):
        """Whether a TP or ETP connection is open to send on. ``_buffer_lock`` must be held."""
        return buffer_hash in self._snd_buffer or self.etp.has_send_session(buffer_hash >> 8, buffer_hash & 0xFF)

    def _put_multi_msg(self, data, dest_address, src_address, priority, pgn, buffer_hash):
        """Open the connection for a multi-packet message and announce it.

        Must be called with ``_buffer_lock`` held, so that the answer to the
        announcement is not processed before the connection is registered.
        """
        message_size = len(data)
        num_packets = (
            int(message_size / 7)
            if (message_size % 7 == 0)
            else int(message_size / 7) + 1
        )

        if dest_address == ParameterGroupNumber.Address.GLOBAL:
            # send BAM
            self.__send_tp_bam(
                src_address, priority, pgn.value, message_size, num_packets
            )
            # init new buffer for this connection
            self._snd_buffer[buffer_hash] = {
                "pgn": pgn.value,
                "priority": priority,
                "message_size": message_size,
                "num_packages": num_packets,
                "data": data,
                "state": self.SendBufferState.SENDING_BM,
                "deadline": time.monotonic() + self._minimum_tp_bam_dt_interval,
                "src_address": src_address,
                "dest_address": ParameterGroupNumber.Address.GLOBAL,
                "next_packet_to_send": 0,
            }
        else:
            if pgn.is_pdu1_format:
                pgn.pdu_specific = 0  # this is 0 for peer-to-peer transfer
            if message_size > self.TP_MAX_MESSAGE_SIZE:
                self.etp.start_send(src_address, dest_address, pgn.value, data)
                return
            # send RTS/CTS
            self.__send_tp_rts(
                    src_address,
                    dest_address,
                    priority,
                    pgn.value,
                    message_size,
                    num_packets,
                    min(self._max_cmdt_packets, num_packets),
                )
            # init new buffer for this connection
            self._snd_buffer[buffer_hash] = {
                "pgn": pgn.value,
                "priority": priority,
                "message_size": message_size,
                "num_packages": num_packets,
                "data": data,
                "state": self.SendBufferState.WAITING_CTS,
                "deadline": time.monotonic() + self.Timeout.T3,
                "src_address": src_address,
                "dest_address": dest_address,
                "next_packet_to_send": 0,
                "next_wait_on_cts": 0,
            }

    def send_pgn(self, data_page, pdu_format, pdu_specific, priority, src_address, data, time_limit, frame_format, dest_address=None):
        pgn = ParameterGroupNumber(data_page, pdu_format, pdu_specific)
        # GLOBAL is sent with BAM, everything else with RTS/CTS
        dest_address = pgn.transport_destination(dest_address)
        if len(data) <= 8:
            # send normal message
            mid = MessageId(priority=priority, parameter_group_number=pgn.value, source_address=src_address)
            self.__send_message(mid.can_id, True, data)
        else:
            max_message_size = self.TP_MAX_MESSAGE_SIZE if dest_address == ParameterGroupNumber.Address.GLOBAL else ISO11783_ETP.MAX_MESSAGE_SIZE
            if len(data) > max_message_size:
                logger.error("message of %d bytes to 0x%02X rejected, the limit is %d", len(data), dest_address, max_message_size)
                return False
            # init sequence
            # known limitation: only one BAM can be sent in parallel to a destination node
            buffer_hash = self._buffer_hash(src_address, dest_address)
            with self._buffer_lock:
                if self._is_sending(buffer_hash) or buffer_hash in self._snd_que:
                    # There is already a sequence active for this pair, or
                    # older messages are waiting: queue up behind them
                    waiting = self._snd_que.setdefault(buffer_hash, deque())
                    if len(waiting) >= self.MAX_QUEUED_MESSAGES:
                        logger.warning("send queue full for src 0x%02X dst 0x%02X, message with PGN %d rejected", src_address, dest_address, pgn.value)
                        return False
                    waiting.append({'buffer_hash': buffer_hash,
                                    'priority': priority,
                                    'src_address': src_address,
                                    'pgn': pgn,
                                    'data': data[:], # the caller may reuse its list
                                    'dest_address': dest_address})
                    return True
                self._put_multi_msg(data, dest_address, src_address, priority, pgn, buffer_hash)
            self.__job_thread_wakeup()

        return True


    def has_send_session(self, src_address, dest_address):
        """Whether a multi-packet message between these addresses is being sent or queued."""
        buffer_hash = self._buffer_hash(src_address, dest_address)
        with self._buffer_lock:
            return self._is_sending(buffer_hash) or buffer_hash in self._snd_que

    def drop_sessions(self, address):
        """Forget every session and queued message in which ``address`` is the local end.

        Nothing is sent, because the address is no longer ours to send from.

        :param int address:
            The source address that was released.
        """
        with self._buffer_lock:
            self._snd_buffer = {key: buf for key, buf in self._snd_buffer.items() if buf['src_address'] != address}
            self._rcv_buffer = {key: buf for key, buf in self._rcv_buffer.items() if buf['dest_address'] != address}
            self._snd_que = {key: waiting for key, waiting in self._snd_que.items() if waiting[0]['src_address'] != address}
            self.etp.drop_sessions(address)

    def _start_queued_messages(self):
        """Start the next waiting message of each connection that is free.

        :return:
            True if at least one message was started.
        :rtype: bool
        """
        with self._buffer_lock:
            ready = [key for key in self._snd_que if not self._is_sending(key)]
            for key in ready:
                message = self._snd_que[key].popleft()
                if not self._snd_que[key]:
                    del self._snd_que[key]
                self._put_multi_msg(**message)
        return bool(ready)

    def async_job_thread(self, now):

        next_wakeup = now + 5.0 # wakeup in 5 seconds

        with self._buffer_lock:
            # check receive buffers for timeout
            for bufid in list(self._rcv_buffer):
                buf = self._rcv_buffer[bufid]
                if buf['deadline'] != 0:
                    if buf['deadline'] > now:
                        if next_wakeup > buf['deadline']:
                            next_wakeup = buf['deadline']
                    else:
                        # deadline reached
                        logger.info("Deadline reached for rcv_buffer src 0x%02X dst 0x%02X", buf['src_address'], buf['dest_address'] )
                        if buf['dest_address'] != ParameterGroupNumber.Address.GLOBAL:
                            # TODO: should we handle retries?
                            self.__send_tp_abort(buf['dest_address'], buf['src_address'], self.ConnectionAbortReason.TIMEOUT, buf['pgn'])
                        # TODO: should we notify our CAs about the cancelled transfer?
                        del self._rcv_buffer[bufid]

            # check send buffers
            for bufid in list(self._snd_buffer):
                buf = self._snd_buffer[bufid]
                if buf['deadline'] != 0:
                    if buf['deadline'] > now:
                        if next_wakeup > buf['deadline']:
                            next_wakeup = buf['deadline']
                    else:
                        # deadline reached
                        if buf['state'] == self.SendBufferState.WAITING_CTS:
                            logger.info("Deadline WAITING_CTS reached for snd_buffer src 0x%02X dst 0x%02X", buf['src_address'], buf['dest_address'] )
                            self.__send_tp_abort(buf['src_address'], buf['dest_address'], self.ConnectionAbortReason.TIMEOUT, buf['pgn'])
                            # TODO: should we notify our CAs about the cancelled transfer?
                            del self._snd_buffer[bufid]
                        elif buf['state'] == self.SendBufferState.SENDING_IN_CTS:
                            while buf['next_packet_to_send'] < buf['num_packages']:
                                package = buf['next_packet_to_send']
                                offset = package * 7
                                data = list(buf['data'][offset:offset + 7])
                                data += [255] * (7 - len(data))
                                data.insert(0, package+1)

                                # modify the snd_buffer state in anticipation
                                # of the message we are about to transmit

                                buf['next_packet_to_send'] += 1

                                should_break = False
                                if package == buf['next_wait_on_cts']:
                                    # wait on next cts
                                    buf['state'] = self.SendBufferState.WAITING_CTS
                                    buf['deadline'] = time.monotonic() + self.Timeout.T3
                                    should_break = True
                                elif self._minimum_tp_rts_cts_dt_interval is not None:
                                    buf['deadline'] = time.monotonic() + self._minimum_tp_rts_cts_dt_interval
                                    should_break = True

                                # state is ready for recv - Now send the message
                                self.__send_tp_dt(buf['src_address'], buf['dest_address'], data)
                                if should_break:
                                    break

                            # recalc next wakeup
                            if next_wakeup > buf['deadline']:
                                next_wakeup = buf['deadline']

                        elif buf['state'] == self.SendBufferState.SENDING_BM:
                            # send next broadcast message...
                            offset = buf['next_packet_to_send'] * 7
                            data = list(buf['data'][offset:offset + 7])
                            data += [255] * (7 - len(data))
                            data.insert(0, buf['next_packet_to_send']+1)

                            # modify the snd_buffer state in anticipation
                            # of the message we are about to transmit

                            buf['next_packet_to_send'] += 1

                            if buf['next_packet_to_send'] < buf['num_packages']:
                                buf['deadline'] = time.monotonic() + self._minimum_tp_bam_dt_interval
                                # recalc next wakeup
                                if next_wakeup > buf['deadline']:
                                    next_wakeup = buf['deadline']
                            else:
                                # done
                                del self._snd_buffer[bufid]

                            # state is updated and ready for recv - now send data
                            self.__send_tp_dt(buf['src_address'], buf['dest_address'], data)
                        elif buf['state'] == self.SendBufferState.TRANSMISSION_FINISHED:
                            del self._snd_buffer[bufid]
                        else:
                            logger.critical("unknown SendBufferState %d", buf['state'])
                            del self._snd_buffer[bufid]

            next_wakeup = min(next_wakeup, self.etp.async_job_thread(now))

        if self._start_queued_messages():
            next_wakeup = now  # run again to schedule the started messages

        return next_wakeup


    def _process_tp_cm(self, mid, dest_address, data, timestamp):
        """Processes a Transport Protocol Connection Management (TP.CM) message

        :param j1939.MessageId mid:
            A MessageId object holding the information extracted from the can_id.
        :param int dest_address:
            The destination address of the message
        :param bytearray data:
            The data contained in the can-message.
        :param float timestamp:
            The timestamp the message was received (mostly) in fractions of Epoch-Seconds.
        """
        control_byte = data[0]
        pgn = data[5] | (data[6] << 8) | (data[7] << 16)

        src_address = mid.source_address
        send_acknowledged = False

        with self._buffer_lock:
            if control_byte == self.ConnectionMode.RTS:
                message_size = data[1] | (data[2] << 8)
                num_packages = data[3]
                max_num_packages = data[4] # Maximum number of segments that can be sent in response to one CTS.
                buffer_hash = self._buffer_hash(src_address, dest_address)
                if buffer_hash in self._rcv_buffer or self.etp.has_receive_session(src_address, dest_address):
                    # according SAE J1939-21 we have to send an ABORT if an active
                    # transmission is already established
                    self.__send_tp_abort(dest_address, src_address, self.ConnectionAbortReason.BUSY, pgn)
                    return

                # limit max number segments
                max_num_packages = min(max_num_packages, num_packages)

                # open new buffer for this connection
                self._rcv_buffer[buffer_hash] = {
                        'pgn': pgn,
                        'message_size': message_size,
                        'num_packages': num_packages,
                        'next_expected_packet': 1,
                        'next_packet': min(self._max_cmdt_packets, max_num_packages),
                        'max_cmdt_packages': self._max_cmdt_packets,
                        'num_packages_max_rec': min(self._max_cmdt_packets, max_num_packages),
                        'data': [],
                        'deadline': time.monotonic() + self.Timeout.T2,
                        'src_address' : src_address,
                        'dest_address' : dest_address,
                    }

                self.__send_tp_cts(dest_address, src_address, self._rcv_buffer[buffer_hash]['num_packages_max_rec'], 1, pgn)
                self.__job_thread_wakeup()
            elif control_byte == self.ConnectionMode.CTS:
                num_packages = data[1]
                next_package_number = data[2] - 1
                buffer_hash = self._buffer_hash(dest_address, src_address)
                if buffer_hash not in self._snd_buffer:
                    self.__send_tp_abort(dest_address, src_address, self.ConnectionAbortReason.RESOURCES, pgn)
                    return
                if num_packages == 0:
                    # SAE J1939/21
                    # receiver requests a pause: it repeats the hold every Th,
                    # and the originator waits up to T4 for the next CTS
                    self._snd_buffer[buffer_hash]['deadline'] = time.monotonic() + self.Timeout.T4
                    self.__job_thread_wakeup()
                    return

                num_packages_all = self._snd_buffer[buffer_hash]["num_packages"]
                if num_packages > num_packages_all:
                    logger.debug("CTS: Allowed more packets %d than complete transmission %d", num_packages, num_packages_all)
                    num_packages = num_packages_all
                if next_package_number + num_packages > num_packages_all:
                    logger.debug("CTS: Allowed more packets %d than needed to complete transmission %d", num_packages, num_packages_all - next_package_number)
                    num_packages = num_packages_all - next_package_number

                self._snd_buffer[buffer_hash]['next_wait_on_cts'] = self._snd_buffer[buffer_hash]['next_packet_to_send'] + num_packages - 1

                self._snd_buffer[buffer_hash]['state'] = self.SendBufferState.SENDING_IN_CTS
                self._snd_buffer[buffer_hash]['deadline'] = time.monotonic()
                self.__job_thread_wakeup()

            elif control_byte == self.ConnectionMode.EOM_ACK:
                buffer_hash = self._buffer_hash(dest_address, src_address)
                if buffer_hash not in self._snd_buffer:
                    self.__send_tp_abort(dest_address, src_address, self.ConnectionAbortReason.RESOURCES, pgn)
                    return
                send_acknowledged = True
                self._snd_buffer[buffer_hash]['state'] = self.SendBufferState.TRANSMISSION_FINISHED
                self._snd_buffer[buffer_hash]['deadline'] = time.monotonic()
                self.__job_thread_wakeup()
            elif control_byte == self.ConnectionMode.BAM:
                message_size = data[1] | (data[2] << 8)
                num_packages = data[3]
                buffer_hash = self._buffer_hash(src_address, dest_address)
                if buffer_hash in self._rcv_buffer:
                    # TODO: should we deliver the partly received message to our CAs?
                    del self._rcv_buffer[buffer_hash]
                    self.__job_thread_wakeup()

                # init new buffer for this connection
                self._rcv_buffer[buffer_hash] = {
                        "pgn": pgn,
                        "message_size": message_size,
                        "num_packages": num_packages,
                        "next_expected_packet": 1,
                        "next_packet": 1,
                        "max_cmdt_packages": self._max_cmdt_packets,
                        "data": [],
                        "deadline": time.monotonic() + self.Timeout.T1,
                        'src_address' : src_address,
                        'dest_address' : dest_address,
                    }
                self.__job_thread_wakeup()
            elif control_byte == self.ConnectionMode.ABORT:
                # if abort received before transmission established -> cancel transmission
                buffer_hash = self._buffer_hash(dest_address, src_address)
                if buffer_hash in self._snd_buffer and self._snd_buffer[buffer_hash]['state'] == self.SendBufferState.WAITING_CTS:
                    self._snd_buffer[buffer_hash]['state'] = self.SendBufferState.TRANSMISSION_FINISHED
                    self._snd_buffer[buffer_hash]['deadline'] = time.monotonic()
                    self.__job_thread_wakeup()
                # TODO: any more abort responses?
                pass
            else:
                raise RuntimeError("Received TP.CM with unknown control_byte %d", control_byte)

        if send_acknowledged:
            # TODO: should we inform the application about the successful transmission?
            # Notify subscribers here to be used for the memory access server to know when to send operation complete
            self.__notify_subscribers(mid.priority, pgn, src_address, dest_address, timestamp, data)

    def _process_tp_dt(self, mid, dest_address, data, timestamp):
        sequence_number = data[0]

        src_address = mid.source_address

        buffer_hash = self._buffer_hash(src_address, dest_address)

        with self._buffer_lock:
            if buffer_hash not in self._rcv_buffer:
                # TODO: LOG/TRACE/EXCEPTION?
                return

            expected_sequence_number = self._rcv_buffer[buffer_hash]['next_expected_packet']
            if sequence_number != expected_sequence_number:
                sequence_error = (
                    "duplicate"
                    if 0 < sequence_number < expected_sequence_number
                    else "invalid"
                )
                if dest_address != ParameterGroupNumber.Address.GLOBAL:
                    # Keep the wire value in the standardized reason range. The
                    # specific sequence error remains available in the exception.
                    self.__send_tp_abort(
                        dest_address,
                        src_address,
                        self.ConnectionAbortReason.RESOURCES,
                        self._rcv_buffer[buffer_hash]['pgn'],
                    )
                del self._rcv_buffer[buffer_hash]
                self.__job_thread_wakeup()
                raise ValueError(
                    "J1939-21 TP.DT packet out of sequence "
                    f"({sequence_error}): "
                    f"expected {expected_sequence_number}, received {sequence_number}"
                )

            # get data
            self._rcv_buffer[buffer_hash]['data'].extend(data[1:])
            self._rcv_buffer[buffer_hash]['next_expected_packet'] += 1

            message_complete = len(self._rcv_buffer[buffer_hash]['data']) >= self._rcv_buffer[buffer_hash]['message_size']
            if message_complete:
                message = self._rcv_buffer.pop(buffer_hash)
                logger.info("finished RCV of PGN {} with size {}".format(message['pgn'], message['message_size']))
                # finished reassembly
                if dest_address != ParameterGroupNumber.Address.GLOBAL:
                    self.__send_tp_eom_ack(dest_address, src_address, message['message_size'], message['num_packages'], message['pgn'])

            # clear to send
            elif (dest_address != ParameterGroupNumber.Address.GLOBAL) and (sequence_number >= self._rcv_buffer[buffer_hash]['next_packet']):

                # send cts
                number_of_packets_that_can_be_sent = min( self._rcv_buffer[buffer_hash]['num_packages_max_rec'], self._rcv_buffer[buffer_hash]['num_packages'] - self._rcv_buffer[buffer_hash]['next_packet'] )
                next_packet_to_be_sent = self._rcv_buffer[buffer_hash]['next_packet'] + 1
                self.__send_tp_cts(dest_address, src_address, number_of_packets_that_can_be_sent, next_packet_to_be_sent, self._rcv_buffer[buffer_hash]['pgn'])

                # calculate next packet number at which a CTS is to be sent
                self._rcv_buffer[buffer_hash]['next_packet'] = min(self._rcv_buffer[buffer_hash]['next_packet'] + self._rcv_buffer[buffer_hash]['num_packages_max_rec'],
                                                                   self._rcv_buffer[buffer_hash]['num_packages'])

                self._rcv_buffer[buffer_hash]['deadline'] = time.monotonic() + self.Timeout.T2

            else:
                self._rcv_buffer[buffer_hash]['deadline'] = time.monotonic() + self.Timeout.T1

            self.__job_thread_wakeup()

        if message_complete:
            # shorten data to message_size
            data = message['data'][:message['message_size']]
            if message['pgn'] == ParameterGroupNumber.PGN.COMMANDED_ADDRESS:
                # route Commanded Address (J1939-81) to the registered CAs and
                # consume it (do not forward to generic subscribers, consistent
                # with ADDRESSCLAIM/REQUEST handling in notify())
                for ca in self._cas_snapshot():
                    ca._process_commanded_address(src_address, data, timestamp)
            else:
                self.__notify_subscribers(mid.priority, message['pgn'], src_address, dest_address, timestamp, data)

    def __send_tp_dt(self, src_address, dest_address, data):
        pgn = ParameterGroupNumber(0, 235, dest_address)
        mid = MessageId(priority=7, parameter_group_number=pgn.value, source_address=src_address)
        self.__send_message(mid.can_id, True, data)

    def __send_tp_abort(self, src_address, dest_address, reason, pgn_value):
        pgn = ParameterGroupNumber(0, 236, dest_address)
        mid = MessageId(priority=7, parameter_group_number=pgn.value, source_address=src_address)
        data = [self.ConnectionMode.ABORT, reason, 0xFF, 0xFF, 0xFF, pgn_value & 0xFF, (pgn_value >> 8) & 0xFF, (pgn_value >> 16) & 0xFF]
        self.__send_message(mid.can_id, True, data)

    def __send_tp_cts(self, src_address, dest_address, num_packets, next_packet, pgn_value):
        pgn = ParameterGroupNumber(0, 236, dest_address)
        mid = MessageId(priority=7, parameter_group_number=pgn.value, source_address=src_address)
        data = [self.ConnectionMode.CTS, num_packets, next_packet, 0xFF, 0xFF, pgn_value & 0xFF, (pgn_value >> 8) & 0xFF, (pgn_value >> 16) & 0xFF]
        self.__send_message(mid.can_id, True, data)

    def __send_tp_eom_ack(self, src_address, dest_address, message_size, num_packets, pgn_value):
        pgn = ParameterGroupNumber(0, 236, dest_address)
        mid = MessageId(priority=7, parameter_group_number=pgn.value, source_address=src_address)
        data = [self.ConnectionMode.EOM_ACK, message_size & 0xFF, (message_size >> 8) & 0xFF, num_packets, 0xFF, pgn_value & 0xFF, (pgn_value >> 8) & 0xFF, (pgn_value >> 16) & 0xFF]
        self.__send_message(mid.can_id, True, data)

    def __send_tp_rts(self, src_address, dest_address, priority, pgn_value, message_size, num_packets, max_cmdt_packets):
        pgn = ParameterGroupNumber(0, 236, dest_address)
        mid = MessageId(priority=priority, parameter_group_number=pgn.value, source_address=src_address)
        data = [self.ConnectionMode.RTS, message_size & 0xFF, (message_size >> 8) & 0xFF, num_packets, max_cmdt_packets, pgn_value & 0xFF, (pgn_value >> 8) & 0xFF, (pgn_value >> 16) & 0xFF]
        self.__send_message(mid.can_id, True, data)

    def __send_acknowledgement(self, control_byte, group_function_value, address_acknowledged, pgn):
        data = [control_byte, group_function_value, 0xFF, 0xFF, address_acknowledged, (pgn & 0xFF), ((pgn >> 8) & 0xFF), ((pgn >> 16) & 0xFF)]
        mid = MessageId(priority=6, parameter_group_number=0x00E800, source_address=255)
        self.__send_message(mid.can_id, True, data)

    def __send_tp_bam(self, src_address, priority, pgn_value, message_size, num_packets):
        pgn = ParameterGroupNumber(0, 236, ParameterGroupNumber.Address.GLOBAL)
        mid = MessageId(priority=priority, parameter_group_number=pgn.value, source_address=src_address)
        data = [self.ConnectionMode.BAM, message_size & 0xFF, (message_size >> 8) & 0xFF, num_packets, 0xFF, pgn_value & 0xFF, (pgn_value >> 8) & 0xFF, (pgn_value >> 16) & 0xFF]
        self.__send_message(mid.can_id, True, data)

    def notify(self, can_id, data, timestamp):
        """Feed incoming CAN message into this ecu.

        If a custom interface is used, this function must be called for each
        29-bit standard message read from the CAN bus.

        :param int can_id:
            CAN-ID of the message (always 29-bit)
        :param bytearray data:
            Data part of the message (0 - 8 bytes)
        :param float timestamp:
            The timestamp field in a CAN message is a floating point number
            representing when the message was received since the epoch in
            seconds.
            Where possible this will be timestamped in hardware.
        """

        mid = MessageId(can_id=can_id)
        pgn = ParameterGroupNumber()
        pgn.from_message_id(mid)

        if pgn.is_pdu2_format:
            # direct broadcast
            self.__notify_subscribers(mid.priority, pgn.value, mid.source_address, ParameterGroupNumber.Address.GLOBAL, timestamp, data)
            return

        # peer to peer
        # pdu_specific is destination Address
        pgn_value = pgn.value & 0x1FF00
        dest_address = pgn.pdu_specific # may be Address.GLOBAL

        # Does this node OWN the destination address, i.e. should it actively
        # participate in the directed transport protocol (RTS/CTS/EOM-ACK)?
        # Ownership is decided by an exact peer-to-peer subscriber address or a
        # registered ControllerApplication. Passive wildcard/callable subscribers
        # must be able to observe directed traffic without the stack answering on
        # the bus, so they do NOT grant ownership here.
        owns_dest = (dest_address == ParameterGroupNumber.Address.GLOBAL)
        if not owns_dest:
            if self.__ecu_is_message_acceptable(dest_address): # simple peer-to-peer reception without adding a controller-application
                owns_dest = True
            else:
                for ca in self._cas_snapshot():
                    if ca.message_acceptable(dest_address):
                        owns_dest = True
                        break

        if pgn_value == ParameterGroupNumber.PGN.ADDRESSCLAIM:
            for ca in self._cas_snapshot():
                ca._process_addressclaim(mid, data, timestamp)
            # Address claims are broadcast and observable by any node on the bus;
            # forward them to subscribers as well so passive monitors can see the
            # NAME/source-address of other nodes.
            self.__notify_subscribers(mid.priority, pgn_value, mid.source_address, dest_address, timestamp, data)
        elif pgn_value == ParameterGroupNumber.PGN.REQUEST:
            for ca in self._cas_snapshot():
                if ca.message_acceptable(dest_address):
                    ca._process_request(mid, dest_address, data, timestamp)
        elif pgn_value == ParameterGroupNumber.PGN.TP_CM:
            # only participate in the transport protocol for owned destinations
            if owns_dest:
                self._process_tp_cm(mid, dest_address, data, timestamp)
        elif pgn_value == ParameterGroupNumber.PGN.DATATRANSFER:
            if owns_dest:
                self._process_tp_dt(mid, dest_address, data, timestamp)
        elif pgn_value in (ParameterGroupNumber.PGN.ETP_CM, ParameterGroupNumber.PGN.ETP_DT):
            if owns_dest:
                process = self.etp.process_cm if pgn_value == ParameterGroupNumber.PGN.ETP_CM else self.etp.process_dt
                with self._buffer_lock:
                    message = process(mid, dest_address, data, timestamp)
                if message is not None:
                    self.__notify_subscribers(*message)
        else:
            # simple single-frame peer-to-peer PDU1: passive delivery only.
            # _notify_subscribers honors wildcard/callable/exact subscribers, so a
            # monitor receives directed frames addressed to any node without the
            # stack having to own the destination address.
            self.__notify_subscribers(mid.priority, pgn_value, mid.source_address, dest_address, timestamp, data)
            return
