"""Wake-on-LAN, which is how a TV is switched on (reference `wol.py`)."""

import contextlib
import re
import socket
import time

PORT = 9
# Wi-Fi drops broadcasts, so more than one.
ROUNDS = 3
SPACING_S = 0.25


def mac(value) -> str | None:
    """`value` as twelve hex digits, or None if it is not the address of one device."""
    digits = re.sub(r"[:.\-\s]", "", value).lower() if isinstance(value, str) else ""
    if not re.fullmatch(r"[0-9a-f]{12}", digits) or digits in ("0" * 12, "f" * 12):
        return None
    return digits


def targets(host: str, own_subnet: str) -> list[str]:
    """Everywhere, each subnet by name and the TV itself: some sets listen to only one
    of these."""
    subnets = dict.fromkeys((own_subnet, host.rpartition(".")[0]))
    return ["255.255.255.255", *(f"{subnet}.255" for subnet in subnets if subnet), host]


def send(macs, to) -> int:
    """Send the packet for each of `macs` and say how many went out. Blocking."""
    sent = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for index in range(ROUNDS):
            if index:
                time.sleep(SPACING_S)
            for address in macs:
                for target in to:
                    with contextlib.suppress(OSError):      # no route there
                        sock.sendto(b"\xff" * 6 + bytes.fromhex(address) * 16,
                                    (target, PORT))
                        sent += 1
    return sent
