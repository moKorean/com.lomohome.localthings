"""The soundbar driver. Pairing is lib/av/driver.py's."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2]))

from lib.av.driver import AvDriver


class Driver(AvDriver):
    DRIVER_ID = "soundbar"
    PREFIX = "localthings_soundbar_"
    CHOICES = (
        "localthings_soundbar_input",
        "localthings_soundbar_sound_mode",
        "localthings_soundbar_rear_position",
    )


homey_export = Driver
