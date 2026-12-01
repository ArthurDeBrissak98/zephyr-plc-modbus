#!/usr/bin/env python3
"""Smoke test for the Zephyr PLC Modbus TCP server.

Start the simulator first, then run this script:

    ./app/build/zephyr/zephyr.exe &
    python3 scripts/smoke_test.py

Exit code 0 means every check passed.
"""

import inspect
import sys
import time

try:
    from pymodbus.client import ModbusTcpClient
except ImportError:  # pragma: no cover
    print("FAIL: pymodbus is not installed (pip install pymodbus)")
    sys.exit(2)

HOST = "127.0.0.1"
PORT = 1502
UNIT_ID = 1

REG_SETPOINT_RPM = 0
REG_CURRENT_RPM = 1
REG_STATE = 2
REG_COMMAND = 5

CMD_START = 1
CMD_STOP = 2

STATE_IDLE = 0
STATE_RUN = 1

failures = []


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print("[{}] {}{}".format(status, label, " -> {}".format(detail) if detail else ""))
    if not condition:
        failures.append(label)


def slave_kwarg(signature):
    """pymodbus renamed the unit-id argument across versions."""
    for name in ("slave", "device_id", "unit"):
        if name in signature.parameters:
            return name
    return None


def main():
    client = ModbusTcpClient(HOST, port=PORT)

    read_kw = slave_kwarg(inspect.signature(client.read_holding_registers))
    write_kw = slave_kwarg(inspect.signature(client.write_register))

    def read(addr, count=1):
        kwargs = {read_kw: UNIT_ID} if read_kw else {}
        return client.read_holding_registers(addr, count=count, **kwargs)

    def write(addr, value):
        kwargs = {write_kw: UNIT_ID} if write_kw else {}
        return client.write_register(addr, value, **kwargs)

    if not client.connect():
        print("FAIL: cannot connect to {}:{}".format(HOST, PORT))
        print("      is the simulator running? (py scripts/build.py run)")
        return 2

    try:
        result = read(REG_SETPOINT_RPM, 3)
        check("read holding registers 0..2", not result.isError(), result)
        if not result.isError():
            regs = result.registers
            check("initial setpoint is 1000 RPM", regs[0] == 1000, regs[0])

        result = write(REG_COMMAND, CMD_START)
        check("write START command", not result.isError(), result)

        time.sleep(2)
        result = read(REG_STATE)
        check(
            "state becomes RUN after START",
            not result.isError() and result.registers[0] == STATE_RUN,
            result,
        )

        result = write(REG_SETPOINT_RPM, 1200)
        check("write setpoint 1200 RPM", not result.isError(), result)

        time.sleep(1)
        result = read(REG_SETPOINT_RPM, 2)
        check(
            "setpoint readback is 1200 RPM",
            not result.isError() and result.registers[0] == 1200,
            result,
        )

        result = write(REG_COMMAND, CMD_STOP)
        check("write STOP command", not result.isError(), result)

        time.sleep(1)
        result = read(REG_STATE)
        check(
            "state becomes IDLE after STOP",
            not result.isError() and result.registers[0] == STATE_IDLE,
            result,
        )
    finally:
        client.close()

    print()
    if failures:
        print("RESULT: {} check(s) failed: {}".format(len(failures), ", ".join(failures)))
        return 1

    print("RESULT: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
