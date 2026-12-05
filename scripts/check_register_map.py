#!/usr/bin/env python3
"""Cross-check the device register map across its four hand-maintained copies.

The register layout and the device list are currently duplicated in:

  * ``app/include/devices.h``    -- register offsets (the firmware's truth)
  * ``app/src/devices.c``        -- the device table (the firmware's truth)
  * ``host/config.json``         -- what the dashboard polls
  * ``host/dashboard.py``        -- register offsets used by the dashboard
  * ``scripts/smoke_test.py``    -- register offsets and devices used by tests
  * ``README.md``                -- the documented register map

Nothing keeps them in sync, and a silent mismatch produces exactly the class of
bug that is hard to diagnose: the dashboard reads the wrong register, or a
command lands on another device's setpoint. This script parses each copy and
fails loudly on any disagreement, so the duplication cannot rot unnoticed.

Run:  python3 scripts/check_register_map.py
Exit: 0 when every copy agrees, 1 otherwise.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

DEVICES_H = REPO / "app" / "include" / "devices.h"
DEVICES_C = REPO / "app" / "src" / "devices.c"
CONFIG_JSON = REPO / "host" / "config.json"
DASHBOARD_PY = REPO / "host" / "dashboard.py"
SMOKE_TEST_PY = REPO / "scripts" / "smoke_test.py"
README_MD = REPO / "README.md"

# Register offsets the firmware and both host-side consumers must agree on.
OFFSET_NAMES = ("TARGET", "CURRENT", "STATE", "COMMAND")

problems: list[str] = []


def fail(message: str) -> None:
    problems.append(message)


def read(path: Path) -> str:
    if not path.exists():
        fail(f"missing file: {path.relative_to(REPO)}")
        return ""
    return path.read_text(encoding="utf-8-sig")


def parse_c_defines(text: str, prefix: str) -> dict[str, int]:
    """Collect ``#define <prefix><NAME> <value>`` integer constants."""
    found: dict[str, int] = {}
    for name in OFFSET_NAMES:
        match = re.search(
            rf"^#define\s+{prefix}{name}\s+(\d+)\s*$", text, re.MULTILINE
        )
        if match:
            found[name] = int(match.group(1))
    return found


def parse_python_constants(text: str, prefix: str) -> dict[str, int]:
    """Collect ``<prefix><NAME> = <value>`` assignments."""
    found: dict[str, int] = {}
    for name in OFFSET_NAMES:
        match = re.search(
            rf"^{prefix}{name}\s*=\s*(\d+)\s*$", text, re.MULTILINE
        )
        if match:
            found[name] = int(match.group(1))
    return found


def parse_status_count_c(text: str, macro: str) -> int | None:
    match = re.search(rf"^#define\s+{macro}\s+(\d+)\s*$", text, re.MULTILINE)
    return int(match.group(1)) if match else None


def parse_status_count_py(text: str, name: str) -> int | None:
    match = re.search(rf"^{name}\s*=\s*(\d+)\s*$", text, re.MULTILINE)
    return int(match.group(1)) if match else None


def parse_device_table_c(text: str) -> list[dict]:
    """Parse the C ``device_table`` initialisers.

    Each entry is a brace-delimited block assigning ``.id``, ``.name``,
    ``.type`` and ``.reg_base``.
    """
    table = re.search(
        r"device_table\[\]\s*=\s*\{(.*?)\n\};", text, re.DOTALL
    )
    if not table:
        fail("could not locate device_table[] in app/src/devices.c")
        return []

    devices: list[dict] = []
    # Entries are separated by "}," at the top level of the initialiser.
    for block in re.finditer(r"\{([^{}]*)\}", table.group(1)):
        body = block.group(1)
        ident = re.search(r"\.id\s*=\s*(\d+)", body)
        name = re.search(r'\.name\s*=\s*"([^"]+)"', body)
        base = re.search(r"\.reg_base\s*=\s*(\d+)", body)
        if ident and name and base:
            devices.append({
                "id": int(ident.group(1)),
                "name": name.group(1),
                "reg_base": int(base.group(1)),
            })

    if not devices:
        fail("device_table[] parsed as empty in app/src/devices.c")
    return devices


def parse_devices_json(text: str) -> list[dict]:
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        fail(f"host/config.json is not valid JSON: {exc}")
        return []

    if not isinstance(raw, dict) or not isinstance(raw.get("devices"), list):
        fail('host/config.json must contain a "devices" array')
        return []

    devices = []
    for entry in raw["devices"]:
        if not isinstance(entry, dict):
            fail("host/config.json: every device must be an object")
            continue
        try:
            devices.append({
                "id": int(entry["id"]),
                "name": str(entry["name"]),
                "reg_base": int(entry["reg_base"]),
            })
        except (KeyError, TypeError, ValueError) as exc:
            fail(f"host/config.json: malformed device entry: {exc}")
    return devices


def parse_devices_py_tuple(text: str, var: str) -> list[dict]:
    """Parse the ``DEVICES = ( {...}, {...} )`` tuple in smoke_test.py."""
    block = re.search(rf"^{var}\s*=\s*\((.*?)\n\)", text, re.DOTALL | re.MULTILINE)
    if not block:
        fail(f"could not locate {var} in scripts/smoke_test.py")
        return []

    devices = []
    for entry in re.finditer(r"\{([^{}]*)\}", block.group(1)):
        body = entry.group(1)
        ident = re.search(r'"id"\s*:\s*(\d+)', body)
        name = re.search(r'"name"\s*:\s*"([^"]+)"', body)
        base = re.search(r'"reg_base"\s*:\s*(\d+)', body)
        if ident and name and base:
            devices.append({
                "id": int(ident.group(1)),
                "name": name.group(1),
                "reg_base": int(base.group(1)),
            })

    if not devices:
        fail(f"{var} parsed as empty in scripts/smoke_test.py")
    return devices


def parse_readme_table(text: str) -> list[dict]:
    """Parse the example register table in README.md.

    Rows look like:  | Pump-1 | 0 | 0 | 1 | 2 | 5 |
    """
    devices = []
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != 6:
            continue
        name, base, target, current, state, command = cells
        if not all(re.fullmatch(r"\d+", v) for v in (base, target, current, state, command)):
            continue
        # Skip the header separator row.
        if set(base) == {"-"}:
            continue
        devices.append({
            "name": name,
            "reg_base": int(base),
            "offsets": {
                "TARGET": int(target) - int(base),
                "CURRENT": int(current) - int(base),
                "STATE": int(state) - int(base),
                "COMMAND": int(command) - int(base),
            },
        })
    return devices


def compare_offsets(label_a: str, a: dict[str, int],
                    label_b: str, b: dict[str, int]) -> None:
    for name in OFFSET_NAMES:
        if name not in a:
            fail(f"{label_a}: missing offset {name}")
        elif name not in b:
            fail(f"{label_b}: missing offset {name}")
        elif a[name] != b[name]:
            fail(
                f"register offset {name} differs: "
                f"{label_a}={a[name]} vs {label_b}={b[name]}"
            )


def compare_devices(label_a: str, a: list[dict],
                    label_b: str, b: list[dict]) -> None:
    key_a = sorted((d["id"], d["name"], d["reg_base"]) for d in a)
    key_b = sorted((d["id"], d["name"], d["reg_base"]) for d in b)
    if key_a != key_b:
        fail(f"device list differs between {label_a} and {label_b}:")
        fail(f"    {label_a}: {key_a}")
        fail(f"    {label_b}: {key_b}")


def compare_named_devices(label_a: str, a: list[dict],
                          label_b: str, b: list[dict]) -> None:
    """Compare name/reg_base pairs, for sources that carry no device id."""
    key_a = sorted((d["name"], d["reg_base"]) for d in a)
    key_b = sorted((d["name"], d["reg_base"]) for d in b)
    if key_a != key_b:
        fail(f"device list differs between {label_a} and {label_b}:")
        fail(f"    {label_a}: {key_a}")
        fail(f"    {label_b}: {key_b}")


def check_windows(label: str, devices: list[dict],
                  command_offset: int, fp_limit: int) -> None:
    """Overlapping or out-of-range windows make registers alias silently."""
    for i, a in enumerate(devices):
        top = a["reg_base"] + command_offset
        if top > 0xFFFF:
            fail(f"{label}: {a['name']} reg_base {a['reg_base']} overflows "
                 f"the 16-bit Modbus address space")
        if top >= fp_limit:
            fail(f"{label}: {a['name']} reg_base {a['reg_base']} reaches "
                 f"{top}, at or above the floating-point extension limit "
                 f"{fp_limit}; this server has no FP callbacks")
        for b in devices[i + 1:]:
            lo, hi = sorted((a["reg_base"], b["reg_base"]))
            if lo == hi:
                fail(f"{label}: {a['name']} and {b['name']} share "
                     f"reg_base {lo}")
            elif hi <= lo + command_offset:
                fail(f"{label}: {a['name']} (base {a['reg_base']}) and "
                     f"{b['name']} (base {b['reg_base']}) have overlapping "
                     f"register windows")


def main() -> int:
    h_text = read(DEVICES_H)
    c_text = read(DEVICES_C)
    json_text = read(CONFIG_JSON)
    dash_text = read(DASHBOARD_PY)
    smoke_text = read(SMOKE_TEST_PY)
    readme_text = read(README_MD)

    # --- register offsets -------------------------------------------------
    h_off = parse_c_defines(h_text, "DEV_REG_")
    c_off = parse_c_defines(c_text, "DEV_REG_")
    dash_off = parse_python_constants(dash_text, "REG_")
    smoke_off = parse_python_constants(smoke_text, "REG_")

    compare_offsets("devices.h", h_off, "dashboard.py", dash_off)
    compare_offsets("devices.h", h_off, "smoke_test.py", smoke_off)
    if c_off:
        compare_offsets("devices.h", h_off, "devices.c", c_off)

    # --- status register count -------------------------------------------
    h_count = parse_status_count_c(h_text, "DEV_REG_STATUS_COUNT")
    dash_count = parse_status_count_py(dash_text, "STATUS_COUNT")
    smoke_count = parse_status_count_py(smoke_text, "STATUS_COUNT")
    counts = {"devices.h": h_count, "dashboard.py": dash_count,
              "smoke_test.py": smoke_count}
    present = {k: v for k, v in counts.items() if v is not None}
    if len(set(present.values())) > 1:
        fail(f"STATUS_COUNT differs across files: {present}")

    # --- device lists -----------------------------------------------------
    c_devices = parse_device_table_c(c_text)
    json_devices = parse_devices_json(json_text)
    smoke_devices = parse_devices_py_tuple(smoke_text, "DEVICES")

    compare_devices("devices.c", c_devices, "host/config.json", json_devices)
    compare_devices("devices.c", c_devices, "smoke_test.py", smoke_devices)

    # --- README documented map -------------------------------------------
    readme_devices = parse_readme_table(readme_text)
    if readme_devices:
        compare_named_devices("devices.c", c_devices, "README.md",
                              readme_devices)
        for entry in readme_devices:
            compare_offsets("devices.h", h_off,
                            f"README.md[{entry['name']}]", entry["offsets"])
    else:
        fail("could not parse the example register table in README.md")

    # --- window sanity ----------------------------------------------------
    # Applied to every copy, not just the firmware table: the host side is
    # where a bad config is introduced, and a config whose windows overlap
    # would make the dashboard poll aliased registers.
    command_offset = h_off.get("COMMAND", 5)
    fp_limit_match = re.search(
        r"^#define\s+MODBUS_FP_EXTENSIONS_LIMIT\s+(\d+)\s*$", h_text, re.MULTILINE
    )
    fp_limit = int(fp_limit_match.group(1)) if fp_limit_match else 5000
    for label, devices in (("devices.c", c_devices),
                           ("host/config.json", json_devices),
                           ("smoke_test.py", smoke_devices)):
        if devices:
            check_windows(label, devices, command_offset, fp_limit)

    # --- report -----------------------------------------------------------
    if problems:
        print("register map is INCONSISTENT:\n")
        for problem in problems:
            print(f"  - {problem}")
        print(f"\n{len(problems)} problem(s) found")
        return 1

    names = ", ".join(d["name"] for d in c_devices)
    print(f"register map OK: offsets {h_off}, "
          f"status count {present.get('devices.h')}, devices [{names}]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
