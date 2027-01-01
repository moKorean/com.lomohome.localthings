#!/usr/bin/env python3
"""Build the driver store images: a group of appliances on white.

    python3 scripts/make_driver_images.py

App Store guideline 1.4: "Driver images should have white background with
recognizable device pictures." The group itself is in appliances_svg, shared with
the app images so the two cannot drift apart.

One artwork rendered at the three required sizes rather than three compositions,
which is what makes them genuinely identical instead of merely similar.
"""

import subprocess
import sys
from pathlib import Path

from appliances_svg import DEFS, GROUP, SHADOW

APP = Path(__file__).resolve().parent.parent
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/localthings-driver-images")
OUT.mkdir(parents=True, exist_ok=True)

SIZES = {"small": 75, "large": 500, "xlarge": 1000}

ARTWORK = f"""<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="1000"
     viewBox="0 0 1000 1000">
  <defs>{DEFS}</defs>
  <rect width="1000" height="1000" fill="#FFFFFF"/>
  <!-- Contact shadow, drawn before the units so they stand on it. -->
  {SHADOW}
{GROUP}
</svg>
"""


# A soundbar with its subwoofer, and a TV on its stand.
_FRAME = """<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="1000"
     viewBox="0 0 1000 1000">
  <defs>{defs}
    <pattern id="mesh" width="14" height="14" patternUnits="userSpaceOnUse">
      <rect width="14" height="14" fill="#333b44"/>
      <circle cx="7" cy="7" r="3.2" fill="#1f252b"/>
    </pattern>
    <linearGradient id="screen" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#2f6fb5"/>
      <stop offset="0.5" stop-color="#1b3f73"/>
      <stop offset="1" stop-color="#101f3a"/>
    </linearGradient>
  </defs>
  <rect width="1000" height="1000" fill="#FFFFFF"/>
  {body}
</svg>
"""
SOUNDBAR = _FRAME.format(defs=DEFS, body="""
  <ellipse cx="770" cy="640" rx="170" ry="24" fill="url(#floorShadow)"/>
  <ellipse cx="480" cy="792" rx="450" ry="38" fill="url(#floorShadow)"/>
  <g stroke="#1f252b" stroke-width="4" stroke-linejoin="round">
    <rect x="640" y="250" width="260" height="390" rx="26" fill="#39424c"/>
    <rect x="664" y="274" width="212" height="342" rx="14" fill="url(#mesh)"/>
    <rect x="60" y="640" width="840" height="140" rx="34" fill="#39424c"/>
    <rect x="84" y="660" width="792" height="100" rx="22" fill="url(#mesh)"/>
  </g>
  <rect x="430" y="700" width="100" height="18" rx="9" fill="#8fd0ff"/>
""")
TV = _FRAME.format(defs=DEFS, body="""
  <ellipse cx="500" cy="812" rx="300" ry="30" fill="url(#floorShadow)"/>
  <path d="M 440 720 H 560 L 590 790 H 410 Z" fill="url(#steelDark)"/>
  <rect x="330" y="784" width="340" height="24" rx="12" fill="#98a1ab"/>
  <rect x="60" y="200" width="880" height="530" rx="18" fill="#1f252b"/>
  <rect x="78" y="218" width="844" height="486" rx="6" fill="url(#screen)"/>
  <path d="M 78 224 L 78 704 L 360 704 L 640 218 L 84 218 Z" fill="#ffffff" opacity="0.10"/>
""")


def render(size: int, destination: Path, artwork: str = ARTWORK) -> None:
    source = OUT / "driver-artwork.svg"
    source.write_text(artwork)
    subprocess.run(
        ["rsvg-convert", "-w", str(size), "-h", str(size), str(source),
         "-o", str(destination)],
        check=True,
    )
    print(f"  {destination.relative_to(APP)}  {size}x{size}")


if __name__ == "__main__":
    print("driver images (appliances on white):")
    directory = APP / "drivers/appliance/assets/images"
    for name, size in SIZES.items():
        render(size, directory / f"{name}.png")
    for driver, artwork in (("soundbar", SOUNDBAR), ("tv", TV)):
        directory = APP / "drivers" / driver / "assets/images"
        directory.mkdir(parents=True, exist_ok=True)
        for name, size in SIZES.items():
            render(size, directory / f"{name}.png", artwork)
