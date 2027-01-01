"""Where a soundbar or TV listens when it is not where appliances listen.

These boards take their ports from the system, and get new ones with every power cycle.
Most of the time they still answer at the usual places. An HW-Q800C, an HW-Q930D and an
HW-Q990B did not: on those the reference found the port only by asking all of them
(its `port_search.py`, whose ranges, rates and conditions these are). Everything but
`and_again` is blocking.
"""

import asyncio
import contextlib
import errno
import secrets
import select
import socket
import threading
import time
from uuid import UUID

from smartthings_local.protocol.coap import (
    ACCEPT,
    CF_CBOR,
    METHOD_GET,
    TYPE_NON,
    URI_PATH,
    build_coap,
    parse_coap,
)
from smartthings_local.protocol.dtls_probe import probe_dtls_ports
from smartthings_local.protocol.ocf_multicast import read_ocf_responder

from lib import probe
from lib.const import MULTICAST_SECURE_PORT, PROBE_PORT_RANGE

SCAN_S = 3.0
STACK_PORT = 5683
REPLY_S = 1.5
# The usual ports first and slowly: a board can go quiet when asked faster.
PASSES = ((PROBE_PORT_RANGE * 3, 10.0),
          (range(32768, 61000), 400.0),
          (range(32768, 61000), 150.0))
GRACE_S = 2.0

_CONTENT = 0x45
_LOCKS: dict[str, threading.Lock] = {}


def moved(host: str, current: int, quick: bool = False) -> list[int]:
    """Ports `host` may have moved to from `current`, or [] while it is still there.

    `probe.moved_ports` asks only for what is advertised, which most of these boards do
    not do. `quick` leaves that question out if something answered without it.
    """
    answering = _speaking(host)
    if current in answering:
        return []
    if not (quick and answering):
        advertised = probe.advertised_ports(host)
        if current in advertised:
            return []
        answering = [*advertised, *answering]
    return [port for port in dict.fromkeys(answering) if port != MULTICAST_SECURE_PORT]


def _speaking(host: str) -> list[int]:
    """The ports a DTLS server answers from when the usual ones are asked.

    Answers, because a board can reply from its real port whichever one was asked. That
    is what 5684 is asked for, which never is the real one.
    """
    try:
        return list(probe_dtls_ports(
            host, [*PROBE_PORT_RANGE, MULTICAST_SECURE_PORT],
            timeout=SCAN_S).responder_ports)
    except Exception:
        return []


def refuses(host: str, port: int) -> bool:
    """Whether `host` says that nothing listens on UDP `port`. So it is switched on."""
    for _attempt in range(2):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(REPLY_S)
            try:
                sock.connect((host, port))
                sock.send(b"\x00")
                sock.recv(64)
                return False
            except ConnectionRefusedError:
                return True
            except OSError:
                continue
    return False


def is_up(host: str) -> bool:
    """Whether anything is at `host` at all. Searching an unused address takes minutes."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(REPLY_S)
        with contextlib.suppress(OSError):
            if sock.connect_ex((host, STACK_PORT)) in (0, errno.ECONNREFUSED):
                return True
    return refuses(host, PROBE_PORT_RANGE[0])


def find(host: str, device_id: str | None = None, stop: threading.Event | None = None,
         passes=None) -> list[int]:
    """Ask every port of `host` who it is, and return the secure ports of the appliance.

    Takes up to about 270 s; `stop` ends it early. Something else can be listening
    there too, so only an answer that names an appliance counts, and with `device_id`
    only that one.
    """
    stop = stop or threading.Event()
    try:
        host = socket.gethostbyname(host)
    except OSError:
        return []
    lock = _LOCKS.setdefault(host, threading.Lock())
    while not lock.acquire(timeout=0.5):
        if stop.is_set():
            return []
    try:
        return _search(host, device_id, stop, passes or PASSES)
    finally:
        lock.release()


def _search(host, device_id, stop, passes) -> list[int]:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        secret = secrets.token_bytes(6)
        for ports, rate in passes:
            found = _ask(sock, secret, host, ports, rate, device_id, stop)
            if found or stop.is_set():
                return found
    return []


def _ask(sock, secret, host, ports, rate, device_id, stop) -> list[int]:
    heard: set[int] = set()
    due = time.monotonic()
    for port in ports:
        if stop.is_set():
            return []
        message = build_coap(
            TYPE_NON, METHOD_GET, secrets.randbits(16), secret + port.to_bytes(2, "big"),
            [(URI_PATH, b"oic"), (URI_PATH, b"res"), (ACCEPT, CF_CBOR)])
        with contextlib.suppress(OSError):      # a full buffer: not asked in this pass
            sock.sendto(message, (host, port))
        # No burst to catch up with after an answer was looked into.
        due = max(due + 1 / rate, time.monotonic())
        if found := _listen(sock, secret, host, due, heard, device_id):
            return found
    return _listen(sock, secret, host, time.monotonic() + GRACE_S, heard, device_id)


def _listen(sock, secret, host, until, heard, device_id) -> list[int]:
    while (left := until - time.monotonic()) > 0:
        if not select.select([sock], [], [], left)[0]:
            break
        try:
            data, (address, port) = sock.recvfrom(2048)
        except OSError:
            continue
        if address != host or port in heard or not _is_answer(data, secret):
            continue
        heard.add(port)
        if found := _appliance_at(host, port, device_id):
            return found
    return []


def _is_answer(data: bytes, secret: bytes) -> bool:
    try:
        _kind, code, _mid, token, _options, _payload = parse_coap(data)
    except Exception:
        return False
    return code == _CONTENT and token[:-2] == secret


def _appliance_at(host: str, port: int, device_id: str | None) -> list[int]:
    who = read_ocf_responder(host, port, timeout=REPLY_S, retries=2)
    if not any(kind.startswith(("oic.d.", "x.com.st.d.")) for kind in who.rt):
        return []
    if device_id and not same_id(who.di, device_id):
        return []
    return [port for port in who.secure_ports if port != MULTICAST_SECURE_PORT]


def same_id(one, other) -> bool:
    """Whether two OCF device ids are the same one, however they are written."""
    try:
        return UUID(str(one)) == UUID(str(other))
    except ValueError:
        return False


# Failures that leave open whether the right port was asked at all.
_UNHEARD = frozenset({
    "error.probe_no_response", "error.probe_no_dtls_server", "error.owner_key_no_answer",
    "error.probe_handshake_refused"})


async def and_again(attempt, host: str, report, stop: threading.Event):
    """`attempt()`, and once more if it heard nothing and a search finds another port.

    Only for an address that somebody entered: one wrong number costs seconds, because
    nothing is there, but a device that is there and stays silent takes minutes.
    """
    try:
        return await attempt()
    except probe.ProbeFailure as failure:
        if failure.error_key not in _UNHEARD or not await asyncio.to_thread(is_up, host):
            raise
        report(stage="search")
        ports = await asyncio.to_thread(_anywhere, host, stop)
        if not ports:
            raise
    probe.SEARCHED[host] = ports
    try:
        return await attempt()
    finally:
        probe.SEARCHED.pop(host, None)


def _anywhere(host: str, stop: threading.Event) -> list[int]:
    """Nothing if a usual port does answer: it was asked, and a wrong key is silence too."""
    speaking = [port for port in _speaking(host) if port != MULTICAST_SECURE_PORT]
    new = [port for port in speaking if port not in PROBE_PORT_RANGE]
    return new or ([] if speaking else find(host, stop=stop))
