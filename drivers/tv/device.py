"""One paired TV. The implementation is lib/av/tv.py's."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2]))

from lib.av.tv import TvDevice


class Device(TvDevice):
    DRIVER_ID = "tv"


homey_export = Device
