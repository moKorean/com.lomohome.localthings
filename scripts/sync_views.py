#!/usr/bin/env python3
"""Copy the pairing and Repair views to the drivers that share them.

    python3 scripts/sync_views.py [--check]

Homey wants a view inside the folder of the driver that opens it. The soundbar and TV
drivers pair and repair with the appliance driver's, so theirs are copies. Edit the ones
in drivers/appliance and run this; `--check` runs in the suite.
"""

import sys
from pathlib import Path

DRIVERS = Path(__file__).resolve().parent.parent / "drivers"
VIEWS = ("pair/configure.html", "repair/reconnect.html")
COPIES = ("soundbar", "tv")


def main() -> int:
    stale = []
    for driver in COPIES:
        for view in VIEWS:
            source, copy = DRIVERS / "appliance" / view, DRIVERS / driver / view
            if copy.is_file() and copy.read_bytes() == source.read_bytes():
                continue
            stale.append(f"{driver}/{view}")
            if "--check" not in sys.argv:
                copy.parent.mkdir(parents=True, exist_ok=True)
                copy.write_bytes(source.read_bytes())
    if stale and "--check" in sys.argv:
        print("views are out of date. run scripts/sync_views.py:", *stale)
        return 1
    print("views up to date" if not stale else f"copied {len(stale)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
