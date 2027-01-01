"""UDP liveness sweep and the /device/0 probe used during pairing."""

import contextlib
import ipaddress
import socket
import time
import zlib
from uuid import UUID

import cbor2
from smartthings_local.errors import (
    AuthenticationError,
    EndpointError,
    FragmentLimitTimeoutError,
    HandshakeRefusedError,
    PeerInitiatedHandshakeError,
    SessionError,
)
from smartthings_local.protocol.dtls_session import DtlsCoapSession

from .const import (
    DTLS_LOCAL_PORT_BASES,
    DTLS_ROUTED_PORT_BASES,
    FRAGMENTED_GET_TIMEOUT_S,
    FRAGMENTED_SETTLE_S,
    LIVENESS_PROBE_TIMEOUT_S,
    MULTICAST_SECURE_PORT,
    PLAINTEXT_PORTS,
    PLAINTEXT_RETRIES,
    PLAINTEXT_TIMEOUT_S,
    PREFERRED_PROBE_PORTS,
    PROBE_GET_TIMEOUT_S,
    PROBE_PORT_RANGE,
)
from .discovery import other_subnet
from .owner_key import OwnerKey, session_credentials
from .per_href import (
    BATCH_QUERY,
    ONE_RESOURCE_ONLY,
    READ_BATCH_QUERY,
    READ_PER_HREF,
    read_every,
    read_one,
)
from .resources import (
    OIC_D,
    OIC_P,
    is_av,
    parse_device0,
    read_serial,
)

# Fatal alerts the appliance sends when it is reading our plaintext handshake
# against an association it still believes is live — the aftermath of a previous
# run that died without close_notify. The handshake never completes, and it never
# will on that 5-tuple, so these are the signal to move to another source port
# rather than to keep retrying or to give up. Matched on the message text because
# pyOpenSSL surfaces the alert only as the third element of an SSL.Error tuple.
_STALE_PEER_ALERTS = (
    "decode error",        # alert 50 — could not parse the record it received
    "unexpected message",  # alert 10 — right record, wrong epoch to expect it in
    "bad record mac",      # alert 20 — decrypted our plaintext against old keys
    "illegal parameter",   # alert 47
    "handshake failure",   # alert 40
)
# The cause the library gives a handshake its TLS layer broke off, whatever the alert.
_TLS_LAYER_FAILED = "DTLS backend failed"


def peer_holds_stale_session(exc: BaseException) -> bool:
    """Whether `exc` is the appliance rejecting a handshake it has stale state for.

    smartthings-local stopped naming the alert in its errors: whatever the appliance
    answered is now a bare SessionError whose cause says that the TLS layer failed. The
    alert itself reaches only the library's log, so a rejected certificate is no longer
    told apart here. That costs two more handshakes, each answered at once; not trying
    another port leaves the appliance out of reach until it forgets the old session.
    """
    if isinstance(exc, (HandshakeRefusedError, PeerInitiatedHandshakeError)):
        return True
    if type(exc) is SessionError and str(exc.__cause__) == _TLS_LAYER_FAILED:
        return True
    text = str(exc).lower()
    return any(alert in text for alert in _STALE_PEER_ALERTS)


def refused_handshake(exc: BaseException) -> bool:
    """Whether the appliance answered the handshake and turned it down.

    An owner key that is turned down looks the same: ask `refuses_owner_key` first.
    """
    return peer_holds_stale_session(exc)


class ProbeFailure(ConnectionError):
    """A pairing failure that knows which of them it is.

    Every way pairing could fail used to raise one of three English sentences
    assembled here, with the underlying exception appended — so an IP with nothing
    on it, an appliance on cloud-only firmware, one still holding the last session,
    and one that will not accept our certificate all read alike, and none of them
    were translated. The reference hit the same wall and split it into a taxonomy
    (mbillow/localthings, "Replace the blanket cannot connect with a real failure
    taxonomy"); this is the same idea over our own failure modes.

    `error_key` is an i18n key the caller translates — probe() is blocking and
    language-free by design, so it names the message rather than rendering it. The
    detail stays in the exception text for the log.
    """

    def __init__(self, error_key: str, detail: str = "", **params):
        self.error_key = error_key
        self.params = params
        super().__init__(detail or error_key)


# Which bucket a failed attempt lands in depends on *when* it failed, not on the
# exception type: the appliance rejects a certificate by completing the handshake
# and then never answering (docs — the handshake is not the discriminator, measured
# while establishing that it checks the identifier and not the signature). So a
# failure before the session is up is a handshake problem, and one after it is up is
# the certificate. This is where we diverge from the reference, which reads
# certificate rejection off a handshake alert; on this hardware that alert does not
# come.
_ERR_NO_RESPONSE = "error.probe_no_response"
_ERR_NO_DTLS = "error.probe_no_dtls_server"
_ERR_HANDSHAKE = "error.probe_handshake_refused"
_ERR_HANDSHAKE_TIMEOUT = "error.probe_handshake_timeout"
_ERR_CERTIFICATE = "error.probe_certificate_refused"
_ERR_LEGACY_BRIDGE = "error.probe_legacy_bridge"
_ERR_TOO_LARGE = "error.probe_state_too_large"
_ERR_OWNER_KEY = "error.probe_owner_key_required"
OWNER_KEY_REQUIRED = _ERR_OWNER_KEY
_ERR_KEY_REFUSED = "error.owner_key_refused"
_ERR_KEY_SILENT = "error.owner_key_no_answer"
_ERR_KEY_UNREADABLE = "error.owner_key_unreadable"

# What a failed handshake raises when nothing came back. Anything else is an answer.
_SILENCE = (TimeoutError, EndpointError, ConnectionRefusedError)

# Failures worth spelling out for an address the user did not ask about.
NAMED_IN_DISCOVERY = frozenset({_ERR_OWNER_KEY})
# Failures in which nothing came back from the appliance itself, which is also what a
# router that does not pass the traffic on looks like.
SILENT = frozenset({_ERR_NO_RESPONSE, _ERR_HANDSHAKE_TIMEOUT, _ERR_KEY_SILENT})

# Samsung's 2018-2022 appliances serve no OCF at all — a small token-authenticated
# REST bridge on this TCP port instead, and nothing on the DTLS range. See
# docs/BACKLOG.md for what porting it would take; this app does not speak it.
LEGACY_BRIDGE_PORT = 8888

# {host: ports} to try ahead of everything else, while lib/av/search.py has some.
SEARCHED: dict[str, list[int]] = {}


def advertised_ports(host: str) -> list[int]:
    """Secure ports `host` names in its own unauthenticated directory, or [].

    Never raises: this is a better first guess, not a requirement, and an appliance
    that does not answer is looked for exactly as it was before this existed. 5684 is
    kept but sorted last, see MULTICAST_SECURE_PORT.
    """
    for plaintext_port in PLAINTEXT_PORTS:
        try:
            from smartthings_local.protocol.ocf_discovery import (
                discover_ocf_secure_ports,
            )

            found = discover_ocf_secure_ports(
                host, discovery_port=plaintext_port,
                timeout=PLAINTEXT_TIMEOUT_S, retries=PLAINTEXT_RETRIES).ports
        except Exception:
            continue
        if found:
            return sorted(dict.fromkeys(found), key=lambda p: p == MULTICAST_SECURE_PORT)
    return []


def moved_ports(host: str, current: int) -> list[int]:
    """Secure ports `host` now advertises in place of `current`, or [].

    Empty while `current` is still advertised. The appliance is then saying it has not
    moved, and whatever is failing is not the port.
    """
    advertised = advertised_ports(host)
    if current in advertised:
        return []
    return [port for port in advertised if port != MULTICAST_SECURE_PORT]


# Bits of `/oic/sec/doxm`'s `sct`, the credential types an appliance supports.
_SCT_PSK = 0x1
_SCT_CERTIFICATE = 0x8


def needs_owner_key(host: str) -> bool:
    """Whether `host` says it takes a pre-shared key and no certificate.

    Asked only once a connection has failed, and only to name the failure. It is read
    without authenticating, so it is a hint rather than proof; but every appliance the
    reference has seen report the key bit alone refused every certificate, and telling
    its owner to issue a fresh one sends them round in a circle.
    """
    sct = _read_doxm(host).get("sct")
    return (isinstance(sct, int) and bool(sct & _SCT_PSK)
            and not sct & _SCT_CERTIFICATE)


def owner_identity(host: str) -> str:
    """The owner UUID `host` reports, or "". It is the identity its owner key goes with.

    Readable by anyone on the network, so it suggests what to enter and proves nothing.
    """
    try:
        owner = UUID(str(_read_doxm(host).get("devowneruuid")))
    except ValueError:
        return ""
    return str(owner) if owner.int else ""


def refuses_owner_key(exc: BaseException) -> bool:
    """Whether `exc` is an appliance breaking off a handshake over the key offered.

    The library reports an alert as a plain SessionError. Its subclasses are an
    appliance saying "not now" or an established session ending, and a silent appliance
    is a timeout.
    """
    return type(exc) in (SessionError, AuthenticationError)


def _read_doxm(host: str) -> dict:
    """`/oic/sec/doxm` as anyone on the network can read it, or {}. Blocking."""
    for plaintext_port in PLAINTEXT_PORTS:
        try:
            from smartthings_local.protocol.ocf_discovery import (
                read_plaintext_ocf_resource,
            )

            result = read_plaintext_ocf_resource(
                host, "/oic/sec/doxm", port=plaintext_port,
                timeout=PLAINTEXT_TIMEOUT_S, retries=PLAINTEXT_RETRIES)
            body = cbor2.loads(result.payload) if result.successful else None
        except Exception:
            continue
        if isinstance(body, dict):
            return body
    return {}


def legacy_bridge_open(host: str, timeout: float = LIVENESS_PROBE_TIMEOUT_S) -> bool:
    """Whether `host` serves the legacy bridge instead of OCF.

    Only ever asked after the DTLS sweep has come up empty, and only to pick the
    message. Both failures the sweep can produce currently tell the user their
    appliance is "probably cloud-only firmware", which for one of these is
    **actively wrong**: it has a local interface, a good one, that this app does
    not speak. Saying so costs one TCP connect on a path that has already given
    up, and turns a dead end into an answer — and into the only way a reporter
    for that family is ever going to find us.

    A positive is strong: 8888 is not a port anything else on a home network
    opens by convention. A negative means nothing either way, so the caller
    falls through to the message it would have used.
    """
    try:
        with socket.create_connection((host, LEGACY_BRIDGE_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def local_source_port(host: str, attempt: int = 0) -> int:
    """Deterministic UDP source port for this device's DTLS socket.

    Must be stable across restarts and unique per device on this Homey: the
    library's socket is unconnected (recvfrom), so two devices sharing a source
    port would mis-demux each other's datagrams. For the usual dotted-IPv4 host
    the last octet is the offset (unique on a /24); anything else folds a stable
    CRC32 into the same 256-wide window. An appliance on another subnet takes its port
    from windows of its own, see DTLS_ROUTED_PORT_BASES.

    `attempt` selects which base that offset is added to. Attempt 0 is the
    stable choice and the only one used in normal operation; later attempts
    exist so a peer holding a stale association on the first port can be reached
    from a 5-tuple it has no state for. See DTLS_LOCAL_PORT_BASES.
    """
    try:
        offset = int(ipaddress.IPv4Address(host)) & 0xFF
        if other_subnet(host) is not None:
            return (DTLS_ROUTED_PORT_BASES[attempt % len(DTLS_ROUTED_PORT_BASES)]
                    + (int(ipaddress.IPv4Address(host)) & 0xFFF))
    except (ipaddress.AddressValueError, ValueError):
        offset = zlib.crc32(host.encode()) & 0xFF
    base = DTLS_LOCAL_PORT_BASES[attempt % len(DTLS_LOCAL_PORT_BASES)]
    return base + offset


def find_live_ports(
    host: str, ports=None, timeout: float = LIVENESS_PROBE_TIMEOUT_S
) -> list[int]:
    """Every port worth a handshake, nominations and rescues together."""
    nominated, rescued = sweep_ports(host, ports, timeout)
    return nominated + rescued


def sweep_ports(
    host: str, ports=None, timeout: float = LIVENESS_PROBE_TIMEOUT_S
) -> tuple[list[int], list[int]]:
    """Narrow the port range before paying for a DTLS handshake.

    UDP is connectionless, but a *connected* UDP socket surfaces the ICMP
    port-unreachable a closed port returns as ECONNREFUSED. So send one probe
    datagram per port and watch for that error:

      ECONNREFUSED       -> closed (device actively rejected it)
      silence / any data -> may be live (open|filtered); a candidate

    The in-process equivalent of `nmap -sU`, minus the root requirement.

    Returns the sweep's own nominations and the rescued preferred ports
    separately, because only the first kind may be second-guessed — see the
    comment on `rescued` below and `speaks_dtls`.
    """
    wanted = list(ports or PROBE_PORT_RANGE)
    candidates = []
    for port in wanted:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
        try:
            sock.connect((host, port))
            # Contents are irrelevant; a real ClientHello is unnecessary just to
            # test for life.
            sock.send(b"\x00")
            try:
                sock.recv(4096)
                candidates.append(port)
            except TimeoutError:
                candidates.append(port)
            except ConnectionRefusedError:
                pass
        except ConnectionRefusedError:
            pass
        except OSError:
            pass
        finally:
            sock.close()

    # The ICMP verdict above is not trustworthy on every network path. The
    # reference integration's issue #192 captured a device on a segregated VLAN
    # where this sweep called three closed ports live while never reporting the
    # one port a concurrent nmap found genuinely open|filtered — and that port was
    # 49154, one of the two we already have strong prior evidence for.
    #
    # So a "not live" verdict does not get to overrule that prior: the
    # historically confirmed ports always get a real handshake attempt.
    #
    # They are appended last, where the reference promotes them to the front.
    # That divergence is deliberate — the reference probes one host the user
    # typed in, while this app sweeps a whole subnet, and most of what answers is
    # not a Samsung appliance. Promoting would spend two guaranteed extra
    # handshakes on every non-appliance host that responds. Appending reaches the
    # same appliance in the #192 case, where the sweep's own candidates all fail
    # first anyway, without making a subnet scan slower for everyone else.
    rescued = [
        port for port in PREFERRED_PROBE_PORTS
        if port in wanted and port not in candidates
    ]
    return order_candidates(candidates), rescued


def order_candidates(ports: list[int]) -> list[int]:
    """Try the historically known DTLS ports first."""
    preferred = [p for p in PREFERRED_PROBE_PORTS if p in ports]
    rest = sorted(p for p in ports if p not in PREFERRED_PROBE_PORTS)
    return preferred + rest


def speaks_dtls(host: str, port: int, timeout: float = 1.0) -> bool | None:
    """Whether a real DTLS server answers on this port, or None if unknowable.

    The UDP sweep above cannot tell a silent port from a DTLS server: anything
    that does not answer with ICMP-unreachable looks live. Measured against the
    air conditioner at 192.168.1.90 it called three ports live where one was, and
    against a host that is not an appliance at all it called three live where none
    were — each of those costs a full handshake to disprove.

    A real DTLS server answers a ClientHello with a HelloVerifyRequest in about
    one round trip, before any certificate work (RFC 6347 §4.2.1), so one exchange
    settles it. The probe is stateless: the server replies without allocating an
    association, so this leaves nothing behind for the real handshake to trip over
    — which matters here, because this app pins a source port per device and an
    orphaned association would be evicted rather than ignored.

    Returns None when the question cannot be answered — the library is older than
    0.1.2 and has no probe, or the host is unreachable in a way that raises rather
    than times out. A None is treated as "try anyway" by the caller, so a failure
    to probe never removes a port the previous behaviour would have attempted.
    """
    try:
        # Imported by path, not `from ... import dtls_probe`: the submodule is not
        # re-exported from the package's __init__, so the `from` form raises
        # ImportError even where the module is present.
        import smartthings_local.protocol.dtls_probe as dtls_probe
    except Exception:
        # Not just ImportError: this is an optional accelerator, and no way for it
        # to fail loading may take pairing down with it.
        return None
    try:
        result = dtls_probe.probe(host, port, stateless=True, retries=1,
                                  timeout=timeout)
    except Exception:
        # `Host is down` and friends arrive as OSError rather than a DEAD result.
        return None
    return "LIVE" in str(getattr(result, "outcome", result)).upper()


def _read_device_types(session) -> tuple:
    """`/oic/d`'s `rt` on an open session, or `()` if the appliance will not say.

    Deliberately cannot fail the probe. `/device/0` has already succeeded by this
    point, so the appliance is reachable and pairable; a board that answers 4.04 on
    `/oic/d` must still pair on its board token, exactly as it did before this read
    existed. Turning a supplementary signal into a pairing failure would be worst on
    the unfamiliar hardware it is meant to help.
    """
    try:
        code, payload = session.get(["oic", "d"], timeout=PROBE_GET_TIMEOUT_S)
        if code != 0x45 or not payload:
            return ()
        decoded = cbor2.loads(payload)
        types = decoded.get("rt") if isinstance(decoded, dict) else None
    except Exception:
        return ()
    if isinstance(types, str):
        types = [types]
    if not isinstance(types, (list, tuple)):
        return ()
    return tuple(str(t) for t in types if str(t) != "oic.wk.d")


def _read_av_identity(session) -> dict:
    """`/oic/d` and `/oic/p` of a soundbar or TV: which one it is, and its model.

    The first has to answer. Without it the device would be paired under its address.
    """
    found = {}
    for href in (OIC_D, OIC_P):
        for _attempt in range(3):
            with contextlib.suppress(*ONE_RESOURCE_ONLY):
                rep = read_one(session, href)
                if rep:
                    found[href] = rep
                break
    if OIC_D not in found:
        raise ConnectionError("the appliance did not say which one it is")
    return found


def _read_with_owner_key(session) -> tuple[dict, str | None]:
    """(resources, how to read them again) over an open owner-key session.

    `/device/0` first, as everywhere else. If it lists links, it is asked for the batch
    by name; if that is not answered either, or there is no `/device/0`, each resource
    is read on its own.
    """
    code, payload = session.get(["device", "0"], timeout=PROBE_GET_TIMEOUT_S)
    resources = parse_device0(cbor2.loads(payload)) if code == 0x45 and payload else {}
    if resources:
        return resources, None
    if code == 0x45 and payload:
        # Twice: a lost reply would leave this appliance on the slow way for good.
        for _attempt in range(2):
            with contextlib.suppress(TimeoutError):
                session.pace()
                code, payload = session.get(
                    ["device", "0"], query=BATCH_QUERY, timeout=PROBE_GET_TIMEOUT_S)
                if code == 0x45 and payload:
                    resources = parse_device0(cbor2.loads(payload))
                break
        if resources:
            return resources, READ_BATCH_QUERY
    elif code not in (0x45, 0x84):
        raise ConnectionError(f"GET /device/0 returned {code >> 5}.{code & 0x1F:02d}")
    resources, _missing = read_every(session)
    if not resources:
        raise ConnectionError("too few of the listed resources answered")
    return resources, READ_PER_HREF


def _no_port_failure(host: str, fallback_key: str, detail: str) -> ProbeFailure:
    """The failure for a host that offered no DTLS port, named correctly.

    Both of the sweep's dead ends say the same thing today — reachable or not,
    probably cloud-only firmware. That is right for most of them and wrong for
    the one family that has a local interface we do not implement, so the bridge
    is checked before either message is chosen. Only on this path: an appliance
    that answers DTLS is never asked, so nothing pays for it.
    """
    if legacy_bridge_open(host):
        return ProbeFailure(
            _ERR_LEGACY_BRIDGE, host=host,
            detail=f"{detail}; TCP {LEGACY_BRIDGE_PORT} is open — legacy bridge",
        )
    return ProbeFailure(fallback_key, host=host, detail=detail)


def probe(host: str, leaf_cert_pem: str, leaf_key_pem: str,
          owner_key: OwnerKey | None = None, report=lambda **_: None,
          fragmented: bool | None = False) -> dict:
    """Find the live port and read /device/0. Blocking; run in an executor.

    Returns {port, serial, resources, device_types}. Raises ConnectionError when no
    port answers.

    The port the appliance names itself goes first. The fixed range is swept after it,
    and only if no session came up on that port: an appliance that completed a
    handshake has been found, and trying eight more ports would not change its answer.

    With an `owner_key` the result also carries `read_mode` and `ephemeral_source_port`,
    which the device needs to read this appliance again.

    `fragmented` keeps the handshake's messages short. Some appliances leave the Wi-Fi for
    several seconds over an ordinary one, and that looks like a timeout (reference #504).
    None tries it once after a timeout; the result says so when it was what worked. It
    costs half a minute on a host that is merely silent, so a search does not.

    `report(stage=…)` is called from this thread as the attempt moves on: `ports`,
    `connect` (with `port`), `read`, `fragmented` while waiting to try that, and `cause`
    while a failure is being explained.
    """

    def attempt_once(port: int, source_attempt: int | None,
                     fragmented=bool(fragmented)) -> dict:
        session = None
        try:
            session = DtlsCoapSession(
                host,
                port,
                **session_credentials(leaf_cert_pem, leaf_key_pem, owner_key, fragmented),
                local_port=(None if source_attempt is None
                            else local_source_port(host, source_attempt)),
            )
            session.connect()
            session.start_reader()
            # Past this line the handshake completed, so a failure from here on is
            # the certificate rather than the connection — see the note above.
            answered.add(port)
            report(stage="read", port=port)
            if fragmented:
                # Small enough to arrive whatever the limit. An appliance silent to this
                # too is refusing the certificate, and not its own state's length.
                session.get(["oic", "d"], timeout=PROBE_GET_TIMEOUT_S)
            if owner_key is not None:
                resources, read_mode = _read_with_owner_key(session)
                types = _read_device_types(session)
                if read_mode == READ_PER_HREF and not types:
                    # Nothing else names a soundbar or TV, so a lost reply is made up for.
                    types = _read_device_types(session)
                if is_av(types):
                    resources = {**resources, **_read_av_identity(session)}
                return {
                    "port": port,
                    "serial": read_serial(resources, host, port),
                    "resources": resources,
                    "device_types": types,
                    "read_mode": read_mode,
                    "ephemeral_source_port": source_attempt is None,
                }
            try:
                code, payload = session.get(
                    ["device", "0"],
                    timeout=FRAGMENTED_GET_TIMEOUT_S if fragmented else PROBE_GET_TIMEOUT_S)
            except FragmentLimitTimeoutError as exc:
                raise ProbeFailure(
                    _ERR_TOO_LARGE, host=host,
                    detail=f"port {port}: /device/0 does not fit short messages") from exc
            if code != 0x45 or not payload:
                raise ConnectionError(
                    f"port {port}: GET /device/0 returned {code >> 5}.{code & 0x1F:02d}"
                )
            resources = parse_device0(cbor2.loads(payload))
            return {
                "port": port,
                "serial": read_serial(resources, host, port),
                "resources": resources,
                "device_types": _read_device_types(session),
                **({"fragmented": True} if fragmented else {}),
            }
        finally:
            if session is not None:
                with contextlib.suppress(Exception):
                    session.close()

    report(stage="ports")
    last_error = None
    unreachable = 0
    answered: set[int] = set()
    advertised = list(dict.fromkeys(
        [*SEARCHED.get(host, ()), *advertised_ports(host)]))
    named = [port for port in advertised if port != MULTICAST_SECURE_PORT]
    rescued: list[int] = []

    def candidates():
        nonlocal rescued
        yield from named
        if answered:
            return
        nominated, rescued = sweep_ports(host)
        yield from (p for p in nominated + rescued if p not in named)
        # Last, and not instead: a board names it whatever its real port is.
        if MULTICAST_SECURE_PORT in advertised and not answered:
            yield MULTICAST_SECURE_PORT

    tried = 0
    refused = False
    spoke = False       # some port took part in a handshake, if only to refuse it
    live = False        # some port was seen to speak DTLS
    silent_port = None  # the first one whose handshake nothing answered
    for port in candidates():
        tried += 1
        # Confirm the port before paying for a handshake, and only when it is
        # about to be tried — probing them all up front would charge the common
        # case, where the first candidate is the historically correct port and
        # answers immediately.
        #
        # Only the sweep's own nominations are second-guessed. The rescued
        # preferred ports exist precisely because a liveness verdict was wrong
        # once (reference #192, a segregated VLAN), and replacing one such verdict
        # with another would put that case back.
        verdict = None if port in rescued else speaks_dtls(host, port)
        if verdict is False:
            unreachable += 1
            continue
        live = live or verdict is True
        # Source-port escalation is nested inside the destination loop rather than
        # wrapped around it: an appliance holding a stale association rejects every
        # destination port identically, so retrying all of them on the same source
        # port would report "no port answered" for a device that is simply waiting
        # to be approached from a 5-tuple it has no state for.
        key_refused = False
        for source_attempt in range(len(DTLS_LOCAL_PORT_BASES)):
            report(stage="connect", port=port)
            try:
                return attempt_once(port, source_attempt)
            except Exception as exc:
                if getattr(exc, "error_key", None) == _ERR_TOO_LARGE:
                    raise
                last_error = exc
                if silent_port is None and isinstance(exc, TimeoutError):
                    silent_port = port
                spoke = spoke or not isinstance(exc, _SILENCE)
                key_refused = key_refused or refuses_owner_key(exc)
                if not peer_holds_stale_session(exc):
                    break
        if (owner_key is not None and isinstance(last_error, TimeoutError)
                and not key_refused and port not in answered):
            # A Family Hub ignores handshakes from the fixed source port and answers
            # one from any other (reference #679).
            try:
                return attempt_once(port, None)
            except Exception as exc:
                last_error = exc
                spoke = spoke or not isinstance(exc, _SILENCE)
        if owner_key is not None and (key_refused or refuses_owner_key(last_error)):
            refused = True
    report(stage="cause")
    if not tried:
        raise _no_port_failure(
            host, _ERR_NO_RESPONSE,
            f"No live DTLS port on {host} in "
            f"{PROBE_PORT_RANGE[0]}-{PROBE_PORT_RANGE[-1]}, and none advertised",
        )
    # Skipped for a host that showed no sign of life: asking costs five seconds and
    # cannot be answered. A television advertises no port and still counts.
    alive = bool(advertised) or last_error is not None
    if owner_key is None and alive and needs_owner_key(host):
        raise ProbeFailure(
            _ERR_OWNER_KEY, host=host,
            detail=f"{host} accepts a pre-shared owner key and no certificate "
                   f"(advertised {advertised}): {last_error}")
    # The sweep hands over the two historical ports whatever it found, so silence from
    # those alone is the same as having found none.
    nothing_there = owner_key is None and not (advertised or answered or spoke or live)
    if nothing_there or (last_error is None and unreachable):
        raise _no_port_failure(
            host, _ERR_NO_DTLS if unreachable else _ERR_NO_RESPONSE,
            f"No DTLS server on {host} in "
            f"{PROBE_PORT_RANGE[0]}-{PROBE_PORT_RANGE[-1]}",
        )
    # `answered` is what separates the two: a handshake that completed on some port
    # and then produced nothing usable points at the certificate, and that is worth
    # saying because the fix is a button in the app settings. Anything else is a
    # connection that never got up, which usually clears by itself. Silence and a
    # refusal are told apart, because an appliance that answers is not switched off.
    key = (_ERR_CERTIFICATE if answered
           else _ERR_HANDSHAKE if spoke
           else _ERR_HANDSHAKE_TIMEOUT)
    if owner_key is not None:
        if not (advertised or answered or spoke or live) and legacy_bridge_open(host):
            raise ProbeFailure(
                _ERR_LEGACY_BRIDGE, host=host,
                detail=f"TCP {LEGACY_BRIDGE_PORT} is open — legacy bridge: {last_error}")
        key = (_ERR_KEY_UNREADABLE if answered
               else _ERR_KEY_REFUSED if refused
               else _ERR_KEY_SILENT if isinstance(last_error, TimeoutError)
               else _ERR_HANDSHAKE)
    if (fragmented is None and owner_key is None and silent_port is not None
            and key == _ERR_HANDSHAKE_TIMEOUT):
        # The ordinary way once more first: a single handshake may simply have been lost,
        # and an appliance connected with short messages goes without push from then on.
        # If that is refused, another source port may be the cure; silence on any of them
        # means it has dropped out.
        # The short way gets two tries, because the appliance may still hold the handshake
        # it dropped out of, and the first only clears that away.
        source_attempt, settled = 0, False
        plan = [False, True, True]
        while plan:
            short = plan.pop(0)
            if short and not settled:
                report(stage="fragmented")
                time.sleep(FRAGMENTED_SETTLE_S)
                settled = True
            else:
                report(stage="connect", port=silent_port)
            try:
                return attempt_once(silent_port, source_attempt, fragmented=short)
            except Exception as exc:
                if getattr(exc, "error_key", None) == _ERR_TOO_LARGE:
                    raise
                last_error = exc
                if answered:
                    key = _ERR_CERTIFICATE
                    break
                if peer_holds_stale_session(exc):
                    source_attempt += 1
                    key = _ERR_HANDSHAKE
                    if not short:
                        plan = [False] if source_attempt < len(DTLS_LOCAL_PORT_BASES) else []
                elif not short:
                    plan = [True, True]
    raise ProbeFailure(
        key, host=host,
        detail=f"No port on {host} completed a session "
               f"(handshake completed on {sorted(answered)}): {last_error}",
    )
