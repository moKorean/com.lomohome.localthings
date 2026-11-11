"""The 8888 bridge's HTTP layer, driven by the committed captures.

Nothing here opens a socket. `LegacyHttpClient` takes its connection from an
`opener`, and every test below hands it a fake one serving a real appliance's
own bodies back at the paths that appliance serves them on. What that buys is
the whole read path verified end to end offline — the request shape, the
response interpretation, the two linked endpoints, the failure mapping, and the
handoff to `lib/legacy_bridge.py` and the registry.

What it deliberately does **not** claim: that a TLS 1.0 handshake completes,
that a token can be obtained, or that any of this reaches a real appliance.
Those need a unit and are a separate layer (`docs/BACKLOG.md`).
"""

import http.client
import io
import json
from pathlib import Path

import pytest

from lib import legacy_bridge as bridge
from lib import registry
from lib.legacy_http import (
    DEVICE_PATH,
    REMOTE_CONTROL_OFF,
    AuthRejected,
    LegacyHttpClient,
    RemoteControlOff,
    coap_text,
    interpret,
    status_to_coap,
)

FIXTURES = Path(__file__).parent.parent.parent / "localthings-reference" / "tests" / "fixtures"

pytestmark = pytest.mark.skipif(not FIXTURES.is_dir(), reason="reference checkout not present")

# The two wrappers the aggregate only links to; everything else arrives in it.
_LINKED = (("Configuration", "configuration"), ("Information", "information"))


def _captures():
    return sorted(FIXTURES.glob("*_8888.json"))


def _bodies(path: Path) -> dict:
    raw = json.loads(path.read_text())
    bodies = raw.get("bodies")
    if bodies is None:
        bodies = bridge.unwrap(*[v for v in raw.values() if isinstance(v, dict)])
    return bodies


def _routes(bodies: dict) -> dict:
    """A capture put back on the wire the way the appliance serves it.

    The captures are already merged — the aggregate plus what its `*Link`
    entries point at — so the linked wrappers are lifted back out onto their own
    endpoints. Leaving them in the aggregate would let a client that never
    fetches them pass.
    """
    linked = {wrapper for wrapper, _ in _LINKED}
    aggregate = {k: v for k, v in bodies.items() if k not in linked}
    routes = {DEVICE_PATH: (200, json.dumps({"Device": aggregate}).encode())}
    # Every wrapper is also served on its own endpoint, which is what a single
    # read fetches; the aggregate is a convenience, not the only way in.
    for resource in bridge.table_for(bodies.get("type")):
        if resource.wrapper in bodies:
            routes[f"{DEVICE_PATH}/{resource.endpoint}"] = (
                200,
                json.dumps({resource.wrapper: bodies[resource.wrapper]}).encode(),
            )
    return routes


class _Response:
    def __init__(self, status, raw):
        self.status = status
        self._raw = raw

    def read(self):
        return self._raw


class _Connection:
    def __init__(self, routes, journal):
        self._routes = routes
        self._journal = journal
        self._response = None
        self.closed = False

    def request(self, method, path, body=None, headers=None):
        self._journal.append({"method": method, "path": path,
                              "headers": dict(headers or {}), "body": body})
        handler = self._routes.get(path, (404, b""))
        if callable(handler):
            handler = handler()
        if isinstance(handler, BaseException):
            raise handler
        self._response = _Response(*handler)

    def getresponse(self):
        return self._response

    def close(self):
        self.closed = True


def _client(routes, token="t0ken"):
    """A client over `routes`, plus the journal of what it sent and the
    connections it opened."""
    journal, connections = [], []

    def opener(host, port, timeout):
        assert timeout, "a request with no timeout can hang to EOF on this firmware"
        connection = _Connection(routes, journal)
        connections.append(connection)
        return connection

    return LegacyHttpClient("10.0.0.9", 8888, token, opener), journal, connections


# --- the corpus is real -------------------------------------------------


def test_there_are_captures_to_check_against():
    """A glob that silently found nothing reads as a pass."""
    captures = _captures()
    assert len(captures) >= 14, f"only {len(captures)} captures found in {FIXTURES}"


# --- the read path, against every capture -------------------------------


@pytest.mark.parametrize("path", _captures(), ids=lambda p: p.stem)
def test_a_sweep_assembles_exactly_what_the_translation_produces(path):
    """The HTTP layer loses nothing between the wire and `resources_for`.

    `tests/test_legacy_bridge.py` already checks `resources_for` against the
    hrefs upstream's own translator produced. This pins the other half: that
    fetching the aggregate and its two linked endpoints and merging them back
    reconstructs the same input, so the committed verification carries over.
    """
    bodies = _bodies(path)
    client, _, _ = _client(_routes(bodies))
    assert client.read_device0() == bridge.resources_for(bodies)


@pytest.mark.parametrize("path", _captures(), ids=lambda p: p.stem)
def test_a_swept_appliance_still_routes_to_a_registry(path):
    """The point of the whole layer: a device this app can then read."""
    client, _, _ = _client(_routes(_bodies(path)))
    resources = client.read_device0()
    assert registry.resolve(resources) is not None, f"{path.stem} routed to nothing"


@pytest.mark.parametrize("path", _captures(), ids=lambda p: p.stem)
def test_every_href_the_sweep_produced_can_be_read_on_its_own(path):
    """A single read must return what the sweep put at that href.

    The two directions are separate code — `to_resources` forward, `endpoint_for`
    back — and a reader that fetched the wrong endpoint would return `{}`, which
    on this app means "leave the capability alone" and looks exactly like a board
    that does not report it. That is the failure CLAUDE.md calls a mapping that
    reads nothing.
    """
    bodies = _bodies(path)
    client, _, _ = _client(_routes(bodies))
    swept = client.read_device0()
    checked = 0
    for href, rep in swept.items():
        endpoint = bridge.endpoint_for(href, client.device_type)
        if endpoint is None:
            # Assembled rather than served: the course table, and the hrefs a
            # fan-out splits off are covered by their own row.
            continue
        assert client.read_resource(href.strip("/").split("/")) == rep, href
        checked += 1
    assert checked, f"{path.stem} produced no directly readable href"


def test_the_linked_endpoints_are_actually_fetched():
    """Information lives behind `InformationLink`, and routing reads its
    `modelNum`. A client that only read the aggregate would pair a device with
    no identity at all."""
    bodies = _bodies(FIXTURES / "washer_tp6x_ww6500_8888.json")
    routes = _routes(bodies)
    assert f"{DEVICE_PATH}/information" in routes
    client, journal, _ = _client(routes)
    resources = client.read_device0()
    assert [entry["path"] for entry in journal] == [
        DEVICE_PATH, f"{DEVICE_PATH}/configuration", f"{DEVICE_PATH}/information",
    ]
    assert resources["/information/vs/0"][bridge.PREFIX + "modelNum"]


def test_a_linked_endpoint_that_fails_costs_only_itself():
    """Its absence costs some capabilities; raising would cost all of them."""
    bodies = _bodies(FIXTURES / "washer_tp6x_ww6500_8888.json")
    routes = _routes(bodies)
    routes[f"{DEVICE_PATH}/configuration"] = OSError("connection reset")
    logged = []
    client, _, _ = _client(routes)
    client._log = logged.append
    resources = client.read_device0()
    assert "/information/vs/0" in resources
    assert "/remotectrl/vs/0" not in resources
    assert any("configuration" in line for line in logged), logged


def test_the_record_type_is_remembered_from_the_sweep():
    """It picks the resource table — a washer's Mode is a cycle, not an
    operating mode — so a single read after a sweep has to use the same one."""
    bodies = _bodies(FIXTURES / "washer_tp6x_ww6500_8888.json")
    client, _, _ = _client(_routes(bodies))
    assert client.device_type is None
    client.read_device0()
    assert client.device_type == "Washer"
    assert bridge.endpoint_for("/course/vs/0", client.device_type) == "mode"
    assert bridge.endpoint_for("/course/vs/0", None) is None


# --- what the firmware does when it is not answering normally -----------


def test_remote_control_off_reads_as_an_outage_in_words():
    """The everyday state of one of these appliances: idle, or Remote Control
    off at the panel. A code in the log would send an owner looking for a
    fault that is not there."""
    routes = {DEVICE_PATH: (403, json.dumps({"errorCode": "SHE-001"}).encode())}
    client, _, _ = _client(routes)
    with pytest.raises(RemoteControlOff) as raised:
        client.read_device0()
    assert REMOTE_CONTROL_OFF in str(raised.value)
    assert "4.03" in str(raised.value)
    assert isinstance(raised.value, ConnectionError)


def test_a_rejected_token_is_its_own_failure():
    """Distinguishable from "nobody answered", because only one of them is
    something re-pairing fixes."""
    routes = {DEVICE_PATH: (401, b"")}
    client, _, _ = _client(routes)
    with pytest.raises(AuthRejected):
        client.read_device0()


def test_the_bridges_own_error_text_is_carried_through():
    routes = {DEVICE_PATH: (400, json.dumps(
        {"errorCode": "SHE-900", "errorDescription": "Control fail, invalid value"}
    ).encode())}
    client, _, _ = _client(routes)
    with pytest.raises(ConnectionError) as raised:
        client.read_device0()
    assert "Control fail, invalid value" in str(raised.value)
    assert not isinstance(raised.value, RemoteControlOff)


def test_an_href_this_bridge_does_not_serve_answers_4_04_without_a_request():
    """`/oic/d` is where the app asks an OCF board what it is. These boards
    serve no OCF at all and nginx answers it with HTML, so asking is worse than
    not asking."""
    client, journal, _ = _client({})
    with pytest.raises(ConnectionError, match=r"4\.04"):
        client.read_resource(["oic", "d"])
    assert journal == []


def test_the_connection_is_closed_even_when_the_appliance_errors():
    """One connection per request and closed after it — see the module
    docstring: a reused connection has no EOF to stop a header-less read."""
    routes = {DEVICE_PATH: (500, b"")}
    client, _, connections = _client(routes)
    with pytest.raises(ConnectionError):
        client.read_device0()
    assert len(connections) == 1
    assert connections[0].closed


def test_every_request_carries_the_token():
    bodies = _bodies(FIXTURES / "washer_tp6x_ww6500_8888.json")
    client, journal, _ = _client(_routes(bodies), token="abc123")
    client.read_device0()
    assert journal
    for entry in journal:
        assert entry["headers"]["Authorization"] == "Bearer abc123", entry["path"]


# --- writes -------------------------------------------------------------


def test_writes_are_refused_rather_than_guessed():
    """Three controls have been removed from this app for being accepted and
    ignored by a board. A fourth, on a transport nobody here can reach, would
    be the same mistake with less evidence."""
    client, journal, _ = _client({})
    with pytest.raises(NotImplementedError):
        client.write(["power", "vs", "0"], {"x.com.samsung.da.power": "On"})
    assert journal == []


# --- the status mapping -------------------------------------------------


@pytest.mark.parametrize("status,code", [
    (200, 0x45), (201, 0x41), (204, 0x44), (206, 0x44),
    (400, 0x80), (401, 0x81), (403, 0x83), (404, 0x84), (405, 0x85),
    (409, 0x80), (500, 0xA0), (503, 0xA0),
])
def test_a_status_maps_to_the_coap_code_the_app_already_handles(status, code):
    assert status_to_coap(status) == code


def test_coap_text_matches_what_the_dtls_session_prints():
    assert coap_text(0x84) == "4.04"
    assert coap_text(0x45) == "2.05"
    assert coap_text(0xA0) == "5.00"


def test_a_body_that_is_not_json_is_kept_as_something_to_show():
    assert interpret(500, b"<html>502 Bad Gateway</html>") == "<html>502 Bad Gateway</html>"
    assert interpret(204, b"") is None
    assert interpret(200, b'{"Device": {}}') == {"Device": {}}


# --- the reason this layer uses http.client at all ----------------------


def _parse(raw: bytes) -> http.client.HTTPResponse:
    class _Socket:
        def makefile(self, *args, **kwargs):
            return io.BytesIO(raw)

    response = http.client.HTTPResponse(_Socket())
    response.begin()
    return response


def test_the_malformed_header_parses_but_takes_the_headers_with_it():
    """Measured 2026-11-11, and it is why `interpret` never looks at a header.

    This firmware sends `X-API-Version : v1.0.0` — a space before the colon.
    `http.client` does not raise on it, which is the whole reason it is used
    here rather than a stricter client. But the defect discards every header
    from that line on, so with it first there are **none** left: no
    `Content-Type` to decide the body's type by, and no `Content-Length`, which
    makes the read run to EOF.
    """
    head = b"HTTP/1.1 200 OK\r\n"
    quirk = b"X-API-Version : v1.0.0\r\n"
    rest = b"Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}TRAILING"

    clean = _parse(head + rest)
    assert clean.getheader("Content-Length") == "2"
    assert clean.read() == b"{}"

    spoiled = _parse(head + quirk + rest)
    assert spoiled.status == 200
    assert spoiled.getheaders() == []
    assert spoiled.read() == b"{}TRAILING"
