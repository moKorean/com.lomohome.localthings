"""Finding an appliance whose DTLS port is not in the fixed range (issue #14).

The port is the appliance's to choose. A refrigerator on 35812 and an oven on 49249
were invisible here: the sweep looked at 49152-49160 and called them cloud-only.
"""

import asyncio
import importlib
import sys
import types

import cbor2
import pytest

from lib import discovery, probe
from lib.owner_key import InvalidOwnerKey, OwnerKey, session_credentials

HOST = "192.0.2.10"
SERIAL = "0TESTSERIAL0001"

# conftest replaces both for every test; these are about the originals.
_fresh = importlib.util.module_from_spec(importlib.util.find_spec("lib.probe"))
_fresh.__spec__.loader.exec_module(_fresh)


def _discovery_answers(monkeypatch, by_port):
    from smartthings_local.protocol import ocf_discovery

    asked = []

    def discover(host, *, discovery_port, timeout, retries):
        asked.append(discovery_port)
        answer = by_port.get(discovery_port, ())
        if isinstance(answer, Exception):
            raise answer
        return types.SimpleNamespace(ports=answer, response_received=bool(answer))

    monkeypatch.setattr(ocf_discovery, "discover_ocf_secure_ports", discover)
    return asked


def test_the_second_plaintext_port_is_asked_only_when_the_first_is_silent(monkeypatch):
    asked = _discovery_answers(monkeypatch, {5683: (35812,)})
    assert _fresh.advertised_ports(HOST) == [35812]
    assert asked == [5683]

    asked = _discovery_answers(monkeypatch, {49153: (49249,)})
    assert _fresh.advertised_ports(HOST) == [49249]
    assert asked == [5683, 49153]


def test_the_multicast_port_is_never_the_first_guess(monkeypatch):
    _discovery_answers(monkeypatch, {5683: (5684, 35812)})
    assert _fresh.advertised_ports(HOST) == [35812, 5684]


def test_a_library_failure_reads_as_no_advertisement(monkeypatch):
    _discovery_answers(monkeypatch, {5683: OSError("x"), 49153: RuntimeError("y")})
    assert _fresh.advertised_ports(HOST) == []


@pytest.mark.parametrize("advertised,current,expected", [
    ([41820], 58227, [41820]),
    ([58227], 58227, []),
    ([41820, 58227], 58227, []),   # still there: the port is not what is failing
    ([5684], 58227, []),           # names nothing
    ([], 58227, []),
])
def test_a_moved_port_is_one_advertised_instead_of_the_stored_one(
        monkeypatch, advertised, current, expected):
    monkeypatch.setattr(probe, "advertised_ports", lambda host: advertised)
    assert probe.moved_ports(HOST, current) == expected


# --- probe ----------------------------------------------------------------


class _Appliance:
    """A DtlsCoapSession that serves `/device/0` on the ports it is told to."""

    def __init__(self, serves, refuses=()):
        self.serves, self.refuses, self.dialled = set(serves), set(refuses), []

    def __call__(self, host, port, **kwargs):
        self.dialled.append(port)
        appliance = self

        class Session:
            def connect(self):
                if port not in appliance.serves | appliance.refuses:
                    raise TimeoutError("timed out")

            def start_reader(self):
                pass

            def get(self, path, timeout=None):
                if port in appliance.refuses:
                    raise TimeoutError("no answer")
                if path != ["device", "0"]:
                    return 0x84, b""
                return 0x45, cbor2.dumps([
                    {"href": "/information/vs/0",
                     "rep": {"x.com.samsung.da.serialNum": SERIAL}}])

            def close(self):
                pass

        return Session()


def _install(monkeypatch, appliance, advertised, swept=()):
    sweeps = []
    monkeypatch.setattr(probe, "advertised_ports", lambda host: list(advertised))
    monkeypatch.setattr(probe, "sweep_ports",
                        lambda host: sweeps.append(host) or (list(swept), []))
    monkeypatch.setattr(probe, "speaks_dtls", lambda host, port: True)
    monkeypatch.setattr(probe, "legacy_bridge_open", lambda host, **_: False)
    monkeypatch.setattr(probe, "DtlsCoapSession", appliance)
    return sweeps


def test_an_appliance_outside_the_range_is_reached_without_sweeping(monkeypatch):
    appliance = _Appliance({35812})
    sweeps = _install(monkeypatch, appliance, [35812])
    result = probe.probe(HOST, "cert", "key")
    assert (result["port"], result["serial"]) == (35812, SERIAL)
    assert sweeps == []


def test_an_appliance_that_advertises_nothing_is_found_as_before(monkeypatch):
    appliance = _Appliance({49154})
    sweeps = _install(monkeypatch, appliance, [], swept=[49154])
    assert probe.probe(HOST, "cert", "key")["port"] == 49154
    assert sweeps == [HOST]


@pytest.mark.parametrize("serves,refuses,expected", [
    ({49154, 5684}, (), 49154),
    ({49154}, {5684}, 49154),
    ({5684}, (), 5684),
])
def test_the_multicast_port_waits_for_the_range(monkeypatch, serves, refuses, expected):
    """A board names 5684 whatever its real port is, so it must not end the search."""
    swept = sorted(serves - {5684})
    _install(monkeypatch, _Appliance(serves, refuses), [5684], swept=swept)
    assert probe.probe(HOST, "cert", "key")["port"] == expected


def test_an_appliance_that_names_no_port_can_still_say_it_wants_a_key(monkeypatch):
    _install(monkeypatch, _Appliance(set()), [], swept=[49154])
    monkeypatch.setattr(probe, "needs_owner_key", lambda host: True)
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "cert", "key")
    assert caught.value.error_key == "error.probe_owner_key_required"


def test_a_silent_host_is_not_asked_about_keys(monkeypatch):
    _install(monkeypatch, _Appliance(set()), [], swept=[49154])
    monkeypatch.setattr(probe, "speaks_dtls", lambda host, port: False)
    monkeypatch.setattr(probe, "needs_owner_key", lambda host: pytest.fail("asked"))
    with pytest.raises(probe.ProbeFailure):
        probe.probe(HOST, "cert", "key")


def test_a_dead_advertised_port_falls_back_to_the_range(monkeypatch):
    appliance = _Appliance({49155})
    _install(monkeypatch, appliance, [35812], swept=[35812, 49155])
    assert probe.probe(HOST, "cert", "key")["port"] == 49155
    assert appliance.dialled == [35812, 49155], "the dead port is not dialled twice"


def test_a_refused_certificate_on_the_advertised_port_ends_the_search(monkeypatch):
    appliance = _Appliance(set(), refuses={35812})
    sweeps = _install(monkeypatch, appliance, [35812], swept=[49154])
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "cert", "key")
    assert caught.value.error_key == "error.probe_certificate_refused"
    assert sweeps == []


# --- appliances that take a key instead -----------------------------------


@pytest.mark.parametrize("sct,expected", [
    (1, True), (8, False), (9, False), (0, False), (None, False), ("1", False),
])
def test_only_the_key_bit_alone_means_a_key_is_needed(monkeypatch, sct, expected):
    from smartthings_local.protocol import ocf_discovery

    monkeypatch.setattr(
        ocf_discovery, "read_plaintext_ocf_resource",
        lambda host, href, **_: types.SimpleNamespace(
            successful=True, payload=cbor2.dumps({"sct": sct})))
    assert _fresh.needs_owner_key(HOST) is expected


def test_a_key_only_appliance_is_named_instead_of_blaming_the_certificate(monkeypatch):
    appliance = _Appliance(set(), refuses={35812})
    _install(monkeypatch, appliance, [35812])
    monkeypatch.setattr(probe, "needs_owner_key", lambda host: True)
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "cert", "key")
    assert caught.value.error_key == "error.probe_owner_key_required"


def test_a_working_appliance_is_never_asked_about_keys(monkeypatch):
    _install(monkeypatch, _Appliance({35812}), [35812])
    monkeypatch.setattr(probe, "needs_owner_key",
                        lambda host: pytest.fail("asked on the success path"))
    probe.probe(HOST, "cert", "key")


# Made up for this test; no appliance has ever held it.
_IDENTITY = "11111111-2222-4333-8444-555555555555"
_KEY = "ab" * 16


def test_an_owner_key_replaces_the_certificate_rather_than_joining_it():
    from smartthings_local.protocol.auth import PskAuth
    from smartthings_local.protocol.dtls_session import DtlsCoapSession

    assert session_credentials("c", "k", None) == {"cert_pem": "c", "key_pem": "k"}
    arguments = session_credentials("c", "k", OwnerKey(_IDENTITY, _KEY))
    assert list(arguments) == ["auth"]
    assert isinstance(arguments["auth"], PskAuth)
    DtlsCoapSession(HOST, 35812, **arguments)   # the library accepts the combination


@pytest.mark.parametrize("identity,key", [
    (_IDENTITY, "deadbeef"), (_IDENTITY, "zz" * 16), ("not-a-uuid", _KEY),
    ("00000000-0000-0000-0000-000000000000", _KEY),
])
def test_a_bad_owner_key_is_refused_without_repeating_it(identity, key):
    with pytest.raises(InvalidOwnerKey) as caught:
        OwnerKey(identity, key)
    assert identity not in str(caught.value) and key not in str(caught.value)
    assert caught.value.__cause__ is None


def test_an_owner_key_does_not_print():
    shown = f"{OwnerKey(_IDENTITY, _KEY)!r} {OwnerKey(_IDENTITY, _KEY)}"
    assert _KEY not in shown and _IDENTITY[:8] not in shown


# --- the subnet sweep -----------------------------------------------------


def test_the_directory_request_is_the_coap_it_claims_to_be():
    raw = discovery._DIRECTORY_REQUEST
    assert raw[0] == 0x41 and raw[1] == 0x01, "confirmable GET, one token byte"
    options, number, at, seen = raw[5:], 0, 0, []
    while at < len(options):
        delta, length = options[at] >> 4, options[at] & 0xF
        at += 1
        if length == 13:
            length = options[at] + 13
            at += 1
        number += delta
        seen.append((number, options[at:at + length]))
        at += length
    assert seen == [(11, b"oic"), (11, b"res"), (15, b"rt=oic.r.doxm")]


@pytest.mark.parametrize("datagram,expected", [
    (b"\x61\x45\x4c\x54\x4c\xff/oic/sec/doxm", True),
    (b"\x61\x84\x4c\x54\x4c\xffoic", False),   # 4.04 from something else on 5683
    (b"\x61\x45\x4c\x54\x4c\xffsensors", False),
    (b"", False),
])
def test_only_an_ocf_answer_makes_a_host_worth_probing(datagram, expected):
    assert discovery._is_ocf_directory(datagram) is expected


@pytest.mark.parametrize("replies,found", [
    ([b"\x61\x45\x4c\x54\x4c\xff/oic/sec/doxm"], True),
    ([b"\x60\x00\x4c\x54", b"\x41\x45\x00\x01\x4c\xff/oic/sec/doxm"], True),
    ([b"\x61\x84\x4c\x54\x4c"], False),
    ([], False),
])
def test_a_directory_is_asked_over_a_real_socket(monkeypatch, replies, found):
    async def run():
        class Server(asyncio.DatagramProtocol):
            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                assert data == discovery._DIRECTORY_REQUEST
                for reply in replies:
                    self.transport.sendto(reply, addr)

        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            Server, local_addr=("127.0.0.1", 0))
        port = transport.get_extra_info("sockname")[1]
        monkeypatch.setattr(discovery, "PLAINTEXT_PORTS", (port,))
        try:
            return port, await discovery._ask_directory(
                "127.0.0.1", asyncio.Semaphore(1), 0.1)
        finally:
            transport.close()

    port, result = asyncio.run(run())
    assert result == (("127.0.0.1", port) if found else None)


def test_the_sweep_lists_a_host_found_either_way_once(monkeypatch):
    async def junk(host, port, sem, timeout):
        return (host, port) if host.endswith(".5") and port == 49154 else None

    async def directory(host, sem, timeout):
        return (host, 5683) if host.endswith((".5", ".9")) else None

    monkeypatch.setattr(discovery, "_probe", junk)
    monkeypatch.setattr(discovery, "_ask_directory", directory)
    found = asyncio.run(discovery.sweep(subnet="192.0.2"))
    assert found == [("192.0.2.5", 49154), ("192.0.2.9", 5683)]


# --- a port that moves while paired ---------------------------------------


@pytest.fixture
def device_module(monkeypatch):
    """lib.appliance.device with the runtime-provided `homey` module stubbed."""
    stub, device = types.ModuleType("homey"), types.ModuleType("homey.device")
    device.Device = type("Device", (), {})
    stub.device = device
    monkeypatch.setitem(sys.modules, "homey", stub)
    monkeypatch.setitem(sys.modules, "homey.device", device)
    return importlib.import_module("lib.appliance.device")


class _State:
    """Just enough of ApplianceDevice for `_follow_moved_port`."""

    def __init__(self, serial=SERIAL):
        self._host, self._port, self._serial = HOST, 58227, serial
        self.homey, self.closed, self.moved = None, 0, None
        self._session = types.SimpleNamespace(close=self._close)

    async def _close(self):
        self.closed += 1

    async def move_to(self, host, port):
        self.moved = (host, port)

    def log(self, *_):
        pass


@pytest.fixture
def paired(monkeypatch, device_module):
    async def setting(_homey, _key):
        return "pem"

    monkeypatch.setattr(device_module.compat, "setting_get", setting)
    monkeypatch.setattr(probe, "advertised_ports", lambda host: [41820])
    monkeypatch.setattr(probe, "probe",
                        lambda host, cert, key: {"port": 41820, "serial": SERIAL})
    return type("Device", (_State, device_module.ApplianceDevice), {})


def test_a_paired_appliance_is_followed_to_its_new_port(paired):
    device = paired()
    assert asyncio.run(device._follow_moved_port()) is True
    assert device.moved == (HOST, 41820)
    assert device.closed == 1, "the old session holds the source port the probe needs"


def test_a_different_appliance_at_the_address_is_not_followed(paired, monkeypatch):
    monkeypatch.setattr(probe, "probe",
                        lambda host, cert, key: {"port": 41820, "serial": "SOMEONE-ELSE"})
    device = paired()
    assert asyncio.run(device._follow_moved_port()) is False
    assert device.moved is None


def test_nothing_is_disturbed_when_the_port_has_not_moved(paired, monkeypatch):
    monkeypatch.setattr(probe, "advertised_ports", lambda host: [58227])
    device = paired()
    assert asyncio.run(device._follow_moved_port()) is False
    assert device.closed == 0


def test_an_appliance_without_a_usable_serial_is_not_followed(paired):
    device = paired(serial=f"{HOST}:58227")
    assert asyncio.run(device._follow_moved_port()) is False


def test_another_appliance_at_the_address_is_disturbed_once(paired, monkeypatch):
    """Probing it takes its session down, and the failed polls go on for days."""
    calls = []
    monkeypatch.setattr(probe, "probe", lambda host, cert, key: (
        calls.append(host) or {"port": 41820, "serial": "SOMEONE-ELSE"}))
    device = paired()
    for _ in range(3):
        assert asyncio.run(device._follow_moved_port()) is False
    assert calls == [HOST]
    monkeypatch.setattr(probe, "advertised_ports", lambda host: [])
    asyncio.run(device._follow_moved_port())
    monkeypatch.setattr(probe, "advertised_ports", lambda host: [41820])
    monkeypatch.setattr(probe, "probe",
                        lambda host, cert, key: {"port": 41820, "serial": SERIAL})
    assert asyncio.run(device._follow_moved_port()) is True, "ours, back again"


def test_a_failed_poll_looks_for_a_moved_port(device_module, monkeypatch):
    class Stop(BaseException):
        pass

    device = object.__new__(type("Device", (device_module.ApplianceDevice,), {}))
    device._failures, device.log = 0, lambda *_: None
    device._poll_interval = lambda: 30
    polls, slept = [], []

    async def poll():
        polls.append(1)
        if len(polls) > 1:
            raise Stop
        raise ConnectionError("gone")

    async def followed():
        return True

    async def nothing():
        pass

    async def sleep(seconds):
        slept.append(seconds)

    device._poll_once, device._follow_moved_port = poll, followed
    device._drop_to_polling = nothing
    monkeypatch.setattr(device_module.asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        asyncio.run(device._poll_loop())
    assert slept == [1.0], "reconnects at once instead of backing off"
    assert device._failures == 0


@pytest.fixture
def driver_module(monkeypatch, device_module):
    driver = types.ModuleType("homey.driver")
    driver.Driver = type("Driver", (), {})
    sys.modules["homey"].driver = driver
    monkeypatch.setitem(sys.modules, "homey.driver", driver)
    return importlib.import_module("lib.appliance.driver")


@pytest.mark.parametrize("key,named", [
    ("error.probe_owner_key_required", True), ("error.probe_handshake_refused", False)])
def test_discovery_names_an_appliance_that_wants_its_key(
        driver_module, monkeypatch, key, named):
    driver = object.__new__(driver_module.ApplianceDriver)
    driver._reset_discovery()
    driver.log = lambda *_: None
    driver._paired_identity = lambda: (set(), set())

    async def identify(*_):
        raise probe.ProbeFailure(key, host=HOST, detail="x")

    async def hint(_host):
        return {}

    async def sweep(**_):
        return [(HOST, 5683)]

    driver._identify, driver._vendor_hint = identify, hint
    monkeypatch.setattr(discovery, "sweep", sweep)
    monkeypatch.setattr(discovery, "local_subnet", lambda: ("192.0.2", "192.0.2.1"))
    asyncio.run(driver._run_discovery("cert", "key", "en"))
    [entry] = driver._discovery["unidentified"]
    assert ("owner key" in (entry["message"] or "")) is named


def test_a_setting_rounded_to_a_fahrenheit_degree_counts_as_applied(driver_module):
    matches = driver_module.ApplianceDriver._value_matches
    assert matches(21.1, 21.4)          # 70 °F is as near as the unit comes
    assert not matches(21.0, 21.5)
