# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
"""Emulate device enumeration and benchmark timing for the mc gain self-test.

The runner starts this file through the Python interpreter. A copy whose file
name starts with "tree" plays the barrier-tree build; any other name plays the
shipped build. Times come from the scenario, one per arm call of that role, so
call N of both roles is the same round (call 0 is the warm-up).
"""

import argparse
import json
import os
from pathlib import Path
import sys


def print_time(scenario: dict, calls: Path, chain: str) -> None:
    """Log this arm call and print the role's time under the round's load."""
    role = "tree" if Path(__file__).name.startswith("tree") else "sub"
    lines = calls.read_text(encoding="utf-8").splitlines()
    prior = sum(line.startswith(role + " ") for line in lines)
    with calls.open("a", encoding="utf-8") as log:
        log.write(f"{role} {chain}\n")
    times, load = scenario["times"][role], scenario.get("load", [1])
    value = times[prior % len(times)] * load[prior % len(load)]
    print(f"bench: utime=0.1s stime=0.1s rtime={value:.6f}s")


def selected_name(scenario: dict, device: dict, enumeration: bool) -> str:
    """Return the device name, or a wrong one for a scripted arm mismatch."""
    role = "tree" if Path(__file__).name.startswith("tree") else "sub"
    if not enumeration and scenario.get("mismatch") in ("both", role):
        return "wrong device"
    return device["name"]


def main() -> int:
    """Print the selected device and log each timed arm from the scenario."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("-init_hw_device", required=True)
    parser.add_argument("-vf", default=None)
    args, _ = parser.parse_known_args()
    path = Path(os.environ["MC_GAIN_STUB"])
    scenario = json.loads(path.read_text(encoding="utf-8"))
    index = int(args.init_hw_device.split(":")[-1])
    enumeration = args.vf is None
    if enumeration:
        with path.with_suffix(".log").open("a", encoding="utf-8") as log:
            log.write(str(index) + "\n")
        if index == scenario.get("probe_index", 0) and "probe_output" in scenario:
            print(scenario["probe_output"])
            return scenario.get("probe_rc", 0)
    if index >= len(scenario["devices"]):
        print(f"Unable to find device with index {index}!")
        print(f"Device {index} selected: decoy (unknown) (0xffff)")
        return 0
    device = scenario["devices"][index]
    name = selected_name(scenario, device, enumeration)
    print(f"Device {index} selected: {name} (discrete) ({device['device_id']})")
    if not enumeration:
        print_time(scenario, path.with_suffix(".calls"), args.vf)
    return 0


if __name__ == "__main__":
    sys.exit(main())
