"""One paired soundbar. The implementation is lib/av/device.py's.

A bar that is off still answers and says so, which is how the reference reads it too. One
that does not answer is therefore disconnected, not off.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2]))

from lib.av.device import AvDevice


class Device(AvDevice):
    DRIVER_ID = "soundbar"


homey_export = Device
