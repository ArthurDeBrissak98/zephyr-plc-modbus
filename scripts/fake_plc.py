#!/usr/bin/env python3
"""Local stand-in for the Zephyr PLC Modbus TCP server.

The repository ships ``app/build/zephyr/zephyr.exe`` as a Linux ELF binary, so
it cannot be executed on a Windows dev host. This script speaks enough Modbus
TCP (FC3 read holding registers, FC6/FC16 write) to exercise the dashboard and
``scripts/smoke_test.py`` end to end.

It mirrors ``app/src/devices.c`` / ``host/config.json``:

  reg_base + 0  target   (read/write)
  reg_base + 1  current  (read only)
  reg_base + 2  state    (read only; 0 IDLE, 1 RUN, 2 FAULT)
  reg_base + 5  command  (write only; 1 START, 2 STOP, 3 RESET)

Devices: Pump-1 (id 0, base 0, target 1000 rpm) and Valve-1 (id 1, base 10,
target 100 %). Like the firmware, the server serves one TCP connection at a
time.

    python scripts/fake_plc.py [--port 1502] [--stall SECONDS]

``--stall`` delays every response without closing the socket, which emulates a
hung device and is what makes the dashboard timeout behaviour observable.
"""

from __future__ import annotations

import argparse
import socket
import struct
import threading
import time

STATE_IDLE, STATE_RUN, STATE_FAULT = 0, 1, 2
CMD_START, CMD_STOP, CMD_RESET = 1, 2, 3

REG_TARGET, REG_CURRENT, REG_STATE, REG_COMMAND = 0, 1, 2, 5

# id -> device parameters, mirroring app/src/devices.c
DEVICES = {
    0: {"base": 0, "name": "Pump-1", "start_target": 1000, "ramp": 10, "limit": 1200},
    1: {"base": 10, "name": "Valve-1", "start_target": 100, "ramp": 5, "limit": 0},
}

EXC_ILLEGAL_FUNCTION = 0x01
EXC_ILLEGAL_ADDRESS = 0x02


class Plc:
    """Device table with the same ramp/interlock behaviour as devices.c."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = {d: STATE_IDLE for d in DEVICES}
        self._target = {d: 0 for d in DEVICES}
        self._current = {d: 0 for d in DEVICES}

    def _device_at(self, addr: int, offset: int):
        for dev_id, cfg in DEVICES.items():
            if addr == cfg["base"] + offset:
                return dev_id
        return None

    def read(self, addr: int):
        """Register value, or None when the address is not mapped."""
        with self._lock:
            for offset, table in ((REG_TARGET, self._target),
                                  (REG_CURRENT, self._current),
                                  (REG_STATE, self._state)):
                dev = self._device_at(addr, offset)
                if dev is not None:
                    return table[dev]
        return None

    def write(self, addr: int, value: int) -> bool:
        """Apply a register write; False when the address is not writable."""
        with self._lock:
            dev = self._device_at(addr, REG_TARGET)
            if dev is not None:
                self._target[dev] = value
                return True

            dev = self._device_at(addr, REG_COMMAND)
            if dev is None:
                return False

            if value == CMD_START and self._state[dev] == STATE_IDLE:
                self._state[dev] = STATE_RUN
                self._target[dev] = DEVICES[dev]["start_target"]
            elif value == CMD_STOP and self._state[dev] == STATE_RUN:
                self._state[dev] = STATE_IDLE
                self._target[dev] = 0
            elif value == CMD_RESET and self._state[dev] == STATE_FAULT:
                self._state[dev] = STATE_IDLE
                self._target[dev] = 0
            return True

    def process(self) -> None:
        """Advance the actuator model one tick."""
        with self._lock:
            for dev, cfg in DEVICES.items():
                if self._state[dev] == STATE_RUN:
                    if self._current[dev] < self._target[dev]:
                        self._current[dev] = min(
                            self._current[dev] + cfg["ramp"], self._target[dev])
                    elif self._current[dev] > self._target[dev]:
                        self._current[dev] = max(
                            self._current[dev] - cfg["ramp"], self._target[dev])
                elif self._current[dev] > 0:
                    self._current[dev] = max(0, self._current[dev] - cfg["ramp"] * 2)

                if (cfg["limit"] and self._state[dev] == STATE_RUN
                        and self._current[dev] > cfg["limit"]):
                    self._state[dev] = STATE_FAULT
                    self._target[dev] = 0


def handle_pdu(plc: Plc, pdu: bytes) -> bytes | None:
    """Build a response PDU, or None when the frame is not understood."""
    if not pdu:
        return None

    fc = pdu[0]

    if fc == 3:  # read holding registers
        if len(pdu) < 5:
            return None
        start, count = struct.unpack(">HH", pdu[1:5])
        if not 1 <= count <= 125:
            return bytes([fc | 0x80, EXC_ILLEGAL_ADDRESS])
        values = [plc.read(start + i) for i in range(count)]
        if any(v is None for v in values):
            return bytes([fc | 0x80, EXC_ILLEGAL_ADDRESS])
        payload = struct.pack(">%dH" % count, *values)
        return bytes([fc, len(payload)]) + payload

    if fc == 6:  # write single register
        if len(pdu) < 5:
            return None
        addr, value = struct.unpack(">HH", pdu[1:5])
        if not plc.write(addr, value):
            return bytes([fc | 0x80, EXC_ILLEGAL_ADDRESS])
        return pdu[:5]

    if fc == 16:  # write multiple registers
        if len(pdu) < 6:
            return None
        start, count, byte_count = struct.unpack(">HHB", pdu[1:6])
        values = struct.unpack(">%dH" % count, pdu[6:6 + byte_count])
        for offset, value in enumerate(values):
            if not plc.write(start + offset, value):
                return bytes([fc | 0x80, EXC_ILLEGAL_ADDRESS])
        return struct.pack(">BHH", fc, start, count)

    return bytes([fc | 0x80, EXC_ILLEGAL_FUNCTION])


def recv_exact(conn: socket.socket, count: int) -> bytes | None:
    """Read exactly `count` bytes, or None once the peer closes."""
    chunks = bytearray()
    while len(chunks) < count:
        chunk = conn.recv(count - len(chunks))
        if not chunk:
            return None
        chunks += chunk
    return bytes(chunks)


def serve_client(conn: socket.socket, plc: Plc, stall: float) -> None:
    """Serve one client until it disconnects, as the firmware does."""
    while True:
        header = recv_exact(conn, 7)
        if header is None:
            return
        trans_id, proto_id, length, unit_id = struct.unpack(">HHHB", header)
        if length < 2:
            return

        pdu = recv_exact(conn, length - 1)
        if pdu is None:
            return

        if stall:
            time.sleep(stall)

        response = handle_pdu(plc, pdu)
        if response is None:
            return

        out = struct.pack(">HHHB", trans_id, proto_id, len(response) + 1, unit_id)
        conn.sendall(out + response)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=1502)
    parser.add_argument("--stall", type=float, default=0.0,
                        help="Delay every response by this many seconds")
    args = parser.parse_args()

    plc = Plc()

    def ticker():
        while True:
            plc.process()
            time.sleep(0.1)

    threading.Thread(target=ticker, daemon=True).start()

    serv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    serv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    serv.bind((args.host, args.port))
    serv.listen(5)
    print("fake PLC listening on {}:{} (stall={}s)".format(
        args.host, args.port, args.stall), flush=True)

    try:
        while True:
            conn, _ = serv.accept()
            with conn:
                try:
                    serve_client(conn, plc, args.stall)
                except OSError:
                    pass
    except KeyboardInterrupt:
        pass
    finally:
        serv.close()


if __name__ == "__main__":
    main()
