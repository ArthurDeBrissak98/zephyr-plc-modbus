#!/usr/bin/env python3
"""Validate .github/workflows/ci.yml: YAML structure + embedded heredocs.

Shell heredocs inside a workflow are not checked by anything until CI runs and
fails. This extracts every `python3 - <<'PY' ... PY` block, compiles it, and
reports syntax errors locally.

    python3 scripts/check_ci_workflow.py
"""

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKFLOW = HERE.parent / ".github" / "workflows" / "ci.yml"

failures = []


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print("[{}] {}{}".format(status, label,
                             " -> {}".format(detail) if detail else ""))
    if not condition:
        failures.append(label)


def main():
    text = WORKFLOW.read_text(encoding="utf-8")

    try:
        import yaml
    except ImportError:
        print("SKIP: pyyaml not installed (pip install pyyaml)")
        yaml = None

    if yaml is not None:
        try:
            doc = yaml.safe_load(text)
            check("workflow is valid YAML", True)
        except yaml.YAMLError as exc:
            check("workflow is valid YAML", False, exc)
            doc = None

        if doc:
            steps = doc["jobs"]["build"]["steps"]
            names = [s.get("name") for s in steps]
            check("job has steps", len(steps) > 0, len(steps))
            check("health regression step present",
                  any("health regression" in (n or "") for n in names), names)
            check("UI probe step present",
                  any("UI probe" in (n or "") for n in names), names)
            check("every step has a name",
                  all(n for n in names), [n for n in names if not n])
            check("every step runs something",
                  all("run" in s or "uses" in s for s in steps),
                  [s.get("name") for s in steps if "run" not in s and "uses" not in s])

    # --- every heredoc'd python block must compile ------------------------
    # Lines inside a `run: |` block are indented; a heredoc body is indented by
    # the same amount, so dedent before compiling.
    blocks = re.findall(r"<<'PY'\n(.*?)\n\s*PY\n", text, re.S)
    check("found embedded python heredocs", len(blocks) > 0, len(blocks))

    for index, block in enumerate(blocks):
        lines = block.split("\n")
        widths = [len(line) - len(line.lstrip()) for line in lines if line.strip()]
        indent = min(widths) if widths else 0
        source = "\n".join(
            line[indent:] if len(line) >= indent else line for line in lines
        )
        try:
            compile(source, "<ci-heredoc-{}>".format(index), "exec")
            check("heredoc #{} compiles".format(index), True)
        except SyntaxError as exc:
            check("heredoc #{} compiles".format(index), False, exc)

    # --- the degraded-config device must really be unmapped ---------------
    firmware = (HERE.parent / "app" / "src" / "devices.c").read_text(encoding="utf-8")
    bases = [int(m) for m in re.findall(r"\.reg_base = (\d+)", firmware)]
    check("firmware device bases parsed", len(bases) >= 2, bases)

    # CI's degraded config keeps Pump-1 mapped (it must stay healthy) and
    # points Valve-1 at an unmapped address, so exactly one device fails.
    config_bases = [int(m) for m in re.findall(r'"reg_base": (\d+)', text)]
    check("CI degraded config uses reg_base 0 and 60",
          config_bases == [0, 60], config_bases)

    def owned_registers(base):
        # A device owns base+0..base+2 and base+5.
        return {base, base + 1, base + 2, base + 5}

    firmware_regs = set()
    for base in bases:
        firmware_regs |= owned_registers(base)

    if len(config_bases) == 2:
        check("CI config device 0 IS mapped (stays healthy)",
              bool(owned_registers(config_bases[0]) & firmware_regs),
              sorted(owned_registers(config_bases[0]) & firmware_regs))
        check("CI config device 1 is NOT mapped (fails alone)",
              not (owned_registers(config_bases[1]) & firmware_regs),
              sorted(owned_registers(config_bases[1]) & firmware_regs))

    print()
    if failures:
        print("RESULT: {} check(s) failed: {}".format(
            len(failures), ", ".join(failures)))
        return 1
    print("RESULT: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
