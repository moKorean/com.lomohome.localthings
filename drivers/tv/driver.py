"""The TV driver. The implementation is lib/av/tv.py's."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2]))

from lib.av.tv import TvDriver


class Driver(TvDriver):
    DRIVER_ID = "tv"
    PREFIX = "localthings_tv_"
    CHOICES = (
        "localthings_tv_input",
        "localthings_tv_sound_mode",
        "localthings_tv_picture_mode",
    )


homey_export = Driver
