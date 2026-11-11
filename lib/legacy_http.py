"""The 8888 bridge's HTTP layer: one request, one response, and what it means.

`lib/legacy_bridge.py` translates the envelope; this turns an appliance's HTTP
into the shape the rest of the app already consumes — `{href: rep}` out of
`read_device0`, one rep out of `read_resource`, and a `ConnectionError` naming
a CoAP code wherever `lib/session.py` would raise one. Nothing here opens a
socket: the connection comes from `opener`, which is what makes the whole of it
checkable against the committed captures without hardware.

**Read-only.** `write` refuses, for the reason `legacy_bridge` gives at length:
these boards answer `204` to things they then discard, and this repository has
already removed three controls that a board accepted and ignored.

Three things this firmware forces, each measured rather than assumed:

* **Its responses are not valid HTTP.** `X-API-Version : v1.0.0` carries a
  space before the colon. `http.client` parses such a response without raising
  — but the defect discards every header from that line on, so with it first
  (measured 2026-11-11) `getheaders()` comes back **empty**, `Content-Length`
  included, and `read()` falls through to reading until the peer closes. Hence
  two rules with no exceptions here: the body's type is decided by trying
  `json.loads` and never by `Content-Type`, and every request carries a
  timeout, because a read to EOF is a read that can hang. It is also why a
  connection is opened per request and closed after it — a reused one has no
  EOF to stop at.
* **No OBSERVE.** There is no subscribe on this class at all; a caller polls.
* **The appliance leaves the network when idle** unless Remote Control is on,
  and answers `403 SHE-001` while it is off. Both are ordinary outages, not
  faults, so that one is raised as `RemoteControlOff` carrying the sentence a
  user can act on rather than the code.
"""

import json
from collections.abc import Callable
from typing import Any

from . import legacy_bridge as bridge
from .const import PROBE_GET_TIMEOUT_S

# The bridge's own port. Unlike the DTLS range there is nothing to sweep: this
# is the only port these appliances open.
LEGACY_HTTP_PORT = 8888

# The whole-device sweep, in the href `lib/session.py` uses for it. This
# firmware has no Collection resource, so it is assembled rather than read.
SEED_HREF = "/device/0"

# Device 0 is the appliance itself. A sibling answers at `/devices/<n>`; there
# is no subdevice concept in this app yet, so only 0 is read (docs/BACKLOG.md).
DEVICE_PATH = "/devices/0"

# Served by their own endpoint rather than embedded in the aggregate.
LINKED_ENDPOINTS = ("configuration", "information")

AUTH_HEADER = "Authorization"

# What every request gets while Remote Control is off at the panel.
REMOTE_CONTROL_OFF_CODE = "SHE-001"
REMOTE_CONTROL_OFF = "Remote Control is off at the appliance"

_HTTP_TO_COAP: dict[int, int] = {
    200: 0x45,  # 2.05 Content
    201: 0x41,  # 2.01 Created
    204: 0x44,  # 2.04 Changed
    400: 0x80,  # 4.00 Bad Request
    401: 0x81,  # 4.01 Unauthorized
    403: 0x83,  # 4.03 Forbidden
    404: 0x84,  # 4.04 Not Found
    405: 0x85,  # 4.05 Method Not Allowed
}


def status_to_coap(status: int) -> int:
    """A CoAP response code for an HTTP status.

    So that a failure on this transport reads the way a failure on the DTLS one
    does and the app's existing handling applies unchanged. An unmapped status
    keeps its class, and anything outside 2xx is a failure.
    """
    mapped = _HTTP_TO_COAP.get(status)
    if mapped is not None:
        return mapped
    if 200 <= status < 300:
        return 0x44  # 2.04 Changed — accepted, nothing more claimed
    if status >= 500:
        return 0xA0  # 5.00 Internal Server Error
    return 0x80  # 4.00 Bad Request


def coap_text(code: int) -> str:
    """`0x84` -> `4.04`, the form `lib/session.py` puts in its errors."""
    return f"{code >> 5}.{code & 0x1F:02d}"


class AuthRejected(ConnectionError):
    """The appliance refused the device token (401).

    A `ConnectionError` so a poll loop treats it as a failed read, and its own
    type so pairing can tell "this token is no good" from "nobody answered".
    """


class RemoteControlOff(ConnectionError):
    """Remote Control is off at the panel, or the appliance has gone idle.

    The everyday state of one of these appliances, not a fault.
    """


def interpret(status: int, raw: bytes) -> Any:
    """A response body as something to act on.

    `dict` for JSON, `str` for a reason the caller can show, `None` for an
    empty body. The headers are not consulted — see the module docstring; on
    this firmware there may not be any.
    """
    if not raw:
        return None
    try:
        body = json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")
    if not isinstance(body, dict):
        return body
    if status == 403 and body.get("errorCode") == REMOTE_CONTROL_OFF_CODE:
        return REMOTE_CONTROL_OFF
    if status >= 400:
        # The bridge's own `Control fail, <...>`, as text.
        description = body.get("errorDescription")
        if isinstance(description, str) and description:
            return description
    return body


class LegacyHttpClient:
    """Reads one 8888 appliance, in `lib/session.py`'s vocabulary.

    `opener(host, port, timeout)` returns an `http.client.HTTPConnection`-shaped
    object. It is injected rather than built because the TLS 1.0 context this
    firmware needs is the one part of the transport no test can exercise — the
    split keeps everything above it checkable.
    """

    def __init__(self, host: str, port: int, token: str,
                 opener: Callable[[str, int, float], Any], log=print):
        self._host = host
        self._port = port
        self._token = token
        self._opener = opener
        self._log = log
        # The `type` the record reports (`Washer`, `Oven`), which picks the
        # resource table. Unknown until the first sweep, and the base table is
        # the right answer until then.
        self._device_type: str | None = None

    @property
    def device_type(self) -> str | None:
        return self._device_type

    def request(self, method: str, path: str, body: dict | None = None,
                timeout: float = PROBE_GET_TIMEOUT_S) -> tuple[int, Any]:
        """One request/response. Returns `(status, interpreted body)`.

        Anything below HTTP — a refused connection, a timeout — propagates, so
        the caller's "the appliance is not answering" handling applies. A status
        the appliance did answer with is returned rather than raised, except
        401: a rejected token is not something a retry fixes.
        """
        payload = None if body is None else json.dumps(body).encode()
        headers = {AUTH_HEADER: f"Bearer {self._token}", "Accept": "*/*"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        conn = self._opener(self._host, self._port, timeout)
        try:
            conn.request(method, path, body=payload, headers=headers)
            response = conn.getresponse()
            raw = response.read()
        finally:
            conn.close()
        if response.status == 401:
            raise AuthRejected(f"{self._host} refused the device token")
        return response.status, interpret(response.status, raw)

    def read_device0(self) -> dict[str, dict]:
        """The whole appliance as `{href: rep}` — what `Session.read_device0`
        returns, assembled from the aggregate plus the two resources it only
        links to.

        A linked resource that fails is left out rather than failing the sweep:
        its absence costs some capabilities, and raising costs all of them.
        """
        status, record = self.request("GET", DEVICE_PATH)
        if status != 200 or not isinstance(record, dict):
            self._fail("GET /device/0", status, record)
        bodies = bridge.unwrap(record)
        for endpoint in LINKED_ENDPOINTS:
            path = f"{DEVICE_PATH}/{endpoint}"
            try:
                linked_status, linked = self.request("GET", path)
            except AuthRejected:
                raise
            except OSError as exc:
                self._log(f"{self._host}: {path} failed ({exc}); leaving it out")
                continue
            if linked_status == 200 and isinstance(linked, dict):
                bodies.update(bridge.unwrap(linked))
            else:
                self._log(f"{self._host}: {path} answered {linked_status}")
        self._device_type = bodies.get("type")
        return bridge.resources_for(bodies)

    def read_resource(self, path_segs: list[str]) -> dict:
        """One resource's own rep, off the sweep path.

        The counterpart to `Session.read_resource`, and the same contract: a
        dict back, an exception on anything else.
        """
        href = "/" + "/".join(path_segs)
        if href == SEED_HREF:
            return self.read_device0()
        endpoint = bridge.endpoint_for(href, self._device_type)
        if endpoint is None:
            raise ConnectionError(
                f"GET {href} -> 4.04 (the 8888 bridge serves no such resource)"
            )
        status, body = self.request("GET", f"{DEVICE_PATH}/{endpoint}")
        if status != 200 or not isinstance(body, dict):
            self._fail(f"GET {href}", status, body)
        bodies = bridge.with_record_type(bridge.unwrap(body), self._device_type)
        return bridge.to_resources(bodies, bridge.table_for(self._device_type)).get(href, {})

    def write(self, path_segs: list[str], body: dict) -> dict:
        """Refused.

        Not an oversight and not a stub to fill in later without evidence. This
        firmware answers `204` to a cycle or a washer setting sent on its own
        and then discards it, which is the exact failure this repository has
        shipped three times over — see `lib/legacy_bridge.py`. A write here
        needs an appliance to confirm it against; docs/BACKLOG.md says what.
        """
        raise NotImplementedError(
            f"writes to the 8888 bridge are not implemented "
            f"(POST /{'/'.join(path_segs)})"
        )

    @staticmethod
    def write_accepted(response: dict) -> bool:
        """Present so this class is shaped like `Session`; unreachable while
        `write` refuses."""
        raise NotImplementedError("writes to the 8888 bridge are not implemented")

    def _fail(self, label: str, status: int, body: Any) -> None:
        detail = body if isinstance(body, str) and body else None
        message = f"{label} -> {coap_text(status_to_coap(status))}"
        if detail:
            message = f"{message} ({detail})"
        if detail == REMOTE_CONTROL_OFF:
            raise RemoteControlOff(message)
        raise ConnectionError(message)
