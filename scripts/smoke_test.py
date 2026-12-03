#!/usr/bin/env python3
"""Smoke test for the Zephyr PLC Modbus TCP server.

Start the simulator first, then run this script:

    ./app/build/zephyr/zephyr.exe &
    python3 scripts/smoke_test.py

The simulator starts with every device in IDLE and no automatic demo, so this
test drives the devices entirely over Modbus. Exit code 0 means every check
passed.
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

# Per-device register layout, relative to reg_base. Mirrors devices.h.
REG_TARGET = 0
REG_CURRENT = 1
REG_STATE = 2
REG_COMMAND = 5
STATUS_COUNT = 3

CMD_START = 1
CMD_STOP = 2
CMD_RESET = 3

STATE_IDLE = 0
STATE_RUN = 1
STATE_FAULT = 2

# Device table, mirrors app/src/devices.c and host/config.json.
DEVICES = (
    {"id": 0, "name": "Pump-1", "reg_base": 0, "start_target": 1000},
    {"id": 1, "name": "Valve-1", "reg_base": 10, "start_target": 100},
)

# A register no device owns, used to check that unmapped addresses fail.
UNMAPPED_REG = 99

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
    client = ModbusTcpClient(HOST, port=PORT, timeout=5)

    read_kw = slave_kwarg(inspect.signature(client.read_holding_registers))
    write_kw = slave_kwarg(inspect.signature(client.write_register))

    def read(addr, count=1):
        kwargs = {read_kw: UNIT_ID} if read_kw else {}
        return client.read_holding_registers(addr, count=count, **kwargs)

    def write(addr, value):
        kwargs = {write_kw: UNIT_ID} if write_kw else {}
        return client.write_register(addr, value, **kwargs)

    def status(reg_base):
        """target, current, state for one device, or None on error."""
        result = read(reg_base, STATUS_COUNT)
        if result.isError():
            return None
        return result.registers[:STATUS_COUNT]

    if not client.connect():
        print("FAIL: cannot connect to {}:{}".format(HOST, PORT))
        print("      is the simulator running? (py scripts/build.py run)")
        return 2

    try:
        # --- bring every device to a known state first, so the test is
        #     deterministic and can be re-run against a running simulator ---
        for device in DEVICES:
            write(device["reg_base"] + REG_COMMAND, CMD_RESET)
            write(device["reg_base"] + REG_COMMAND, CMD_STOP)

        time.sleep(0.5)
        for device in DEVICES:
            values = status(device["reg_base"])
            check(
                "{}: idle after STOP".format(device["name"]),
                values is not None
                and values[REG_STATE] == STATE_IDLE
                and values[REG_TARGET] == 0,
                values,
            )

        # --- nothing may start or retarget a device on its own ---
        time.sleep(3)
        for device in DEVICES:
            values = status(device["reg_base"])
            check(
                "{}: stays idle without commands (no auto-demo)".format(
                    device["name"]),
                values is not None
                and values[REG_STATE] == STATE_IDLE
                and values[REG_TARGET] == 0,
                values,
            )

        # --- START every device ---
        for device in DEVICES:
            result = write(device["reg_base"] + REG_COMMAND, CMD_START)
            check("{}: write START".format(device["name"]),
                  not result.isError(), result)

        time.sleep(2)
        for device in DEVICES:
            values = status(device["reg_base"])
            check(
                "{}: runs after START with default target".format(device["name"]),
                values is not None
                and values[REG_STATE] == STATE_RUN
                and values[REG_TARGET] == device["start_target"],
                values,
            )

        # --- per-device target writes ---
        for device in DEVICES:
            new_target = 700 if device["id"] == 0 else 40
            result = write(device["reg_base"] + REG_TARGET, new_target)
            check("{}: write target {}".format(device["name"], new_target),
                  not result.isError(), result)

        time.sleep(1)
        for device in DEVICES:
            expected = 700 if device["id"] == 0 else 40
            values = status(device["reg_base"])
            check(
                "{}: target readback is {}".format(device["name"], expected),
                values is not None and values[REG_TARGET] == expected,
                values,
            )

        # --- a device must not be affected by a command to another one ---
        result = write(DEVICES[0]["reg_base"] + REG_COMMAND, CMD_STOP)
        check("{}: write STOP".format(DEVICES[0]["name"]),
              not result.isError(), result)

        time.sleep(1)
        values = status(DEVICES[0]["reg_base"])
        check(
            "{}: idle after its own STOP".format(DEVICES[0]["name"]),
            values is not None and values[REG_STATE] == STATE_IDLE,
            values,
        )
        values = status(DEVICES[1]["reg_base"])
        check(
            "{}: unaffected by Pump STOP".format(DEVICES[1]["name"]),
            values is not None and values[REG_STATE] == STATE_RUN,
            values,
        )

        # --- STOP the remaining device ---
        for device in DEVICES[1:]:
            result = write(device["reg_base"] + REG_COMMAND, CMD_STOP)
            check("{}: write STOP".format(device["name"]),
                  not result.isError(), result)

        time.sleep(1)
        for device in DEVICES:
            values = status(device["reg_base"])
            check(
                "{}: idle after STOP".format(device["name"]),
                values is not None and values[REG_STATE] == STATE_IDLE,
                values,
            )

        # --- an unmapped register must be rejected ---
        result = read(UNMAPPED_REG, 1)
        check("unmapped register {} is rejected".format(UNMAPPED_REG),
              result.isError(), result)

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
