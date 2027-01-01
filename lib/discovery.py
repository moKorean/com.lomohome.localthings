"""Find Samsung appliances on the local subnet.

Homey's own discovery strategies are no help here: these appliances advertise
nothing over mDNS or SSDP (checked against a real network — the only service types
present belonged to Matter/Thread and unrelated vendors). ARP can confirm one
address at a time but cannot enumerate. So discovery is an active sweep.

The single-host liveness probe in probe.py treats silence as "maybe live", which is
useless across a whole subnet because absent hosts are silent too. What makes a
sweep possible is that a live appliance *answers* a junk datagram on its DTLS port
with an alert record. Only actual replies count as candidates here, so absent hosts
and closed ports both drop out and there are no false positives to chase with
expensive handshakes.

Measured on a real /24: 2286 host/port pairs in about 15s.

That finds only appliances whose DTLS port is in the fixed range. One that listens
somewhere else is found by the question every OCF device answers in the clear, where
its directory is, and `probe` then asks it for the port.
"""

import asyncio
import contextlib
import ipaddress
import socket
import weakref

from .const import PLAINTEXT_PORTS, PROBE_PORT_RANGE

REPLY_TIMEOUT_S = 1.0
CONCURRENCY = 192

# {event loop: {host: lock}}. See `turn`.
_TURNS = weakref.WeakKeyDictionary()


def turn(host: str) -> asyncio.Lock:
    """Held by whoever connects to `host` outside the session of its own device.

    The source port is chosen by address, so two at once take each other's answers.
    """
    locks = _TURNS.setdefault(asyncio.get_running_loop(), {})
    return locks.setdefault(host, asyncio.Lock())


def local_subnet(default: str = "192.168.1") -> tuple[str, str]:
    """(subnet_base, own_address) for the interface facing the LAN.

    Connecting a UDP socket picks the outbound route without sending anything.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 53))
        own = sock.getsockname()[0]
    except OSError:
        return default, ""
    finally:
        sock.close()
    parts = own.split(".")
    if len(parts) != 4:
        return default, own
    return ".".join(parts[:3]), own


def parse_host(value) -> str:
    """The IPv4 address somebody typed for an appliance, or ValueError.

    Any subnet will do: whether it can be reached is for the network to say. Only what
    can never be one appliance is refused.
    """
    address = ipaddress.IPv4Address(str(value or "").strip())
    if (address.is_loopback or address.is_multicast or address.is_reserved
            or int(address) >> 24 == 0):
        raise ValueError(f"{address} is not an appliance's address")
    return str(address)


def other_subnet(host: str) -> str | None:
    """The /24 base of `host` if it is not the Homey's own, else None.

    None as well when either cannot be told, which leaves everything as it is for an
    appliance beside the Homey.
    """
    try:
        base = str(ipaddress.IPv4Address(host)).rpartition(".")[0]
        own_base, own = local_subnet()
    except (ValueError, OSError):
        return None
    return base if own and base != own_base else None


async def sweep_for(host: str) -> list[tuple[str, int]]:
    """Where an appliance last seen at `host` may be now.

    Its own subnet first. An address handed out again comes from the same range, and
    that is not the Homey's when the two are on different subnets.
    """
    base = other_subnet(host)
    there = await sweep(subnet=base) if base else []
    return there + [found for found in await sweep() if found not in there]


async def _probe(host: str, port: int, sem: asyncio.Semaphore, timeout: float):
    """(host, port) if the address answered, else None."""
    async with sem:
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        try:
            await loop.sock_connect(sock, (host, port))
            # Contents are irrelevant — the appliance answers with a DTLS alert
            # whatever it receives, and that reply is the whole signal.
            await loop.sock_sendall(sock, b"\x00")
            try:
                await asyncio.wait_for(loop.sock_recv(sock, 2048), timeout)
                return host, port
            except (TimeoutError, ConnectionRefusedError, OSError):
                return None
        except (ConnectionRefusedError, OSError):
            return None
        finally:
            sock.close()


# CoAP GET /oic/res?rt=oic.r.doxm, confirmable. The filter keeps the answer to one
# small datagram. Uri-Path is option 11 and Uri-Query option 15.
_DIRECTORY_REQUEST = (
    b"\x41\x01\x4c\x54\x4c"
    b"\xb3oic\x03res"
    b"\x4d\x01rt=oic.r.doxm"
)
_COAP_CONTENT = 0x45


def _is_ocf_directory(datagram: bytes) -> bool:
    """A 2.05 that talks about OCF resources. Other things on a home network listen
    on the CoAP port too, and each one let through costs a full round of probing."""
    return len(datagram) > 4 and datagram[1] == _COAP_CONTENT and b"oic" in datagram


async def _ask_directory(host: str, sem: asyncio.Semaphore, timeout: float):
    """(host, plaintext port) if an OCF device answers there, else None."""
    port = PLAINTEXT_PORTS[0]
    async with sem:
        loop = asyncio.get_running_loop()
        # Not connected: these stacks may answer from a port other than the one asked,
        # and a connected socket would drop that answer.
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        try:
            for _attempt in range(2):
                await loop.sock_sendto(sock, _DIRECTORY_REQUEST, (host, port))
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(timeout):
                        while True:
                            data, peer = await loop.sock_recvfrom(sock, 2048)
                            # A bare acknowledgement: the answer itself follows.
                            if peer[0] == host and data[1:2] != b"\x00":
                                return (host, port) if _is_ocf_directory(data) else None
            return None
        except OSError:
            return None
        finally:
            sock.close()


async def sweep(
    subnet: str | None = None,
    ports=None,
    timeout: float = REPLY_TIMEOUT_S,
    skip=(),
) -> list[tuple[str, int]]:
    """Addresses on `subnet` that answered, lowest host first.

    The port is the one that answered, which for a host found through its directory is
    the plaintext one. Callers identify the host and take the port from that.

    `skip` drops addresses that need no probing — Homey's own address, and hosts
    already paired.
    """
    base, own = local_subnet() if subnet is None else (subnet, "")
    excluded = {own, *(skip or ())} - {""}
    sem = asyncio.Semaphore(CONCURRENCY)

    targets = [
        (f"{base}.{n}", port)
        for n in range(1, 255)
        for port in (ports or PROBE_PORT_RANGE)
        if f"{base}.{n}" not in excluded
    ]
    results = await asyncio.gather(
        *(_probe(host, port, sem, timeout) for host, port in targets),
        *(_ask_directory(host, sem, timeout)
          for host in dict.fromkeys(host for host, _port in targets)),
    )

    # One entry per host: a device answering on two ports is still one appliance,
    # and the port that answered first in range order is the one to try.
    found: dict[str, int] = {}
    for item in results:
        if item and item[0] not in found:
            found[item[0]] = item[1]
    return sorted(found.items(), key=lambda kv: [int(p) for p in kv[0].split(".")])


# Samsung OUI prefixes seen on appliances here plus well-known Samsung blocks. This
# list is *deliberately not* used to decide whether to probe an address: it is
# necessarily incomplete, and skipping a host because its prefix is missing would
# hide a real appliance. It only labels a responder that failed to identify, so the
# user can tell "not a Samsung appliance" from "a Samsung appliance this app can't
# talk to" — two very different situations that look identical otherwise.
SAMSUNG_OUIS = frozenset({
    "34:55:e5", "34:fc:99", "1c:e8:9e",   # observed on appliances
    "00:12:fb", "00:15:b9", "00:16:32", "00:17:c9", "00:1a:8a", "00:21:19",
    "00:24:54", "08:08:c2", "10:2b:41", "24:4b:81", "38:16:d1", "40:16:3b",
    "4c:3c:16", "50:32:75", "54:88:0e", "5c:0a:5b", "5c:49:7d", "68:27:37",
    "6c:2f:2c", "70:2a:d5", "78:1f:db", "78:bd:bc", "84:25:db", "8c:71:f8",
    "8c:c8:cd", "94:35:0a", "9c:02:98", "a0:07:98", "a8:db:03", "ac:5f:3e",
    "b4:79:a7", "bc:14:85", "c0:bd:d1", "c8:19:f7", "cc:07:ab", "d0:22:be",
    "d4:e8:b2", "e8:50:8b", "ec:1f:72", "f0:5a:03", "f4:7b:5e", "fc:8f:90",
})


def oui(mac: str) -> str:
    """Normalised three-octet prefix, or '' if this isn't a MAC."""
    parts = str(mac or "").strip().lower().replace("-", ":").split(":")
    if len(parts) < 3:
        return ""
    return ":".join(part.zfill(2) for part in parts[:3])


def vendor_hint(mac: str) -> dict:
    """{oui, is_samsung} for a responder that would not identify.

    `is_samsung` False means "not in our list", not "not Samsung" — the wording shown
    to the user has to keep that distinction, because the list cannot be complete.
    """
    prefix = oui(mac)
    if not prefix:
        return {"oui": "", "is_samsung": None}
    return {"oui": prefix, "is_samsung": prefix in SAMSUNG_OUIS}
