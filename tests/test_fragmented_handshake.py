"""Appliances that leave the Wi-Fi while an ordinary handshake is under way.

Some washers, dryers, refrigerators and heat pumps drop off the network for several
seconds when a handshake message is too long for one Wi-Fi frame, and answer once the
client offers `max_fragment_length` (reference #504, #1025, measured there on such
appliances). From here it looks like issues #11 and #16: the appliance is there, and
the connection times out. None of these appliances is available to this project.
"""

import asyncio
import contextlib
import socket
import threading

import pytest
from smartthings_local.errors import FragmentLimitTimeoutError

from lib import probe
from lib.cert import mint_self_signed
from lib.owner_key import session_credentials
from lib.session import Session
from tests.test_advertised_port import device_module, driver_module  # noqa: F401
from tests.test_owner_key_entry import HOST, KEY, SERIAL, Appliance, reach  # noqa: F401

TIMED_OUT = "error.probe_handshake_timeout"


def _fragmented(kwargs) -> bool:
    return "auth" in kwargs


def _drops_off(_port, kwargs):
    return None if _fragmented(kwargs) else TimeoutError("handshake timed out")


@pytest.fixture(autouse=True)
def waited(monkeypatch):
    """The pauses that were taken, without taking them."""
    pauses = []
    monkeypatch.setattr(probe.time, "sleep", pauses.append)
    monkeypatch.setattr(
        "lib.owner_key.fragmenting_provider", lambda *_: "fragmenting", raising=False)
    return pauses


def test_a_handshake_that_times_out_is_tried_again_in_small_messages(reach, waited):  # noqa: F811
    reach(Appliance(handshake=_drops_off))
    stages = []
    result = probe.probe(HOST, "cert", "key", fragmented=None,
                         report=lambda **now: stages.append(now["stage"]))
    assert result["serial"] == SERIAL
    assert result["fragmented"] is True
    assert waited == [probe.FRAGMENTED_SETTLE_S], "it needs time to come back"
    assert "fragmented" in stages


def test_an_ordinary_appliance_is_never_asked_twice(reach, waited):  # noqa: F811
    appliance = reach(Appliance())
    result = probe.probe(HOST, "cert", "key", fragmented=None)
    assert "fragmented" not in result
    assert len(appliance.built) == 1 and not waited


def test_a_search_does_not_wait_for_every_silent_host(reach, waited):  # noqa: F811
    appliance = reach(Appliance(handshake=_drops_off))
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "cert", "key")
    assert caught.value.error_key == TIMED_OUT
    assert not waited and not any(_fragmented(kwargs) for _port, kwargs in appliance.built)


def _after(*answers):
    """A handshake that answers the n-th attempt with the n-th of `answers`."""
    script = list(answers)
    return lambda _port, kwargs: script.pop(0)(kwargs) if script else None


def _silent(_kwargs):
    return TimeoutError("handshake timed out")


def _stale(_kwargs):
    return ConnectionError("tlsv1 alert decode error")


def test_one_lost_handshake_does_not_change_how_an_appliance_is_read(reach, waited):  # noqa: F811
    """Short messages would cost it push for good, so the ordinary way goes first again."""
    reach(Appliance(handshake=_after(_silent)))
    assert "fragmented" not in probe.probe(HOST, "cert", "key", fragmented=None)
    assert not waited


def test_an_appliance_that_answers_the_retry_is_not_one_that_dropped_out(reach, waited):  # noqa: F811
    """It held the lost handshake and refused the next. Another port is the cure."""
    appliance = reach(Appliance(handshake=_after(_silent, _stale)))
    assert "fragmented" not in probe.probe(HOST, "cert", "key", fragmented=None)
    ports = [kwargs["local_port"] for _port, kwargs in appliance.built]
    assert ports[0] == ports[1] != ports[2] and not waited


def test_one_that_refuses_and_then_goes_silent_did_drop_out(reach, waited):  # noqa: F811
    """Back on the Wi-Fi it refuses, for the handshake it still holds. The next ordinary
    one drives it off again."""
    appliance = reach(Appliance(handshake=_after(_silent, _stale, _silent)))
    assert probe.probe(HOST, "cert", "key", fragmented=None)["fragmented"] is True
    assert [_fragmented(kwargs) for _port, kwargs in appliance.built] == [
        False, False, False, True]
    assert waited == [probe.FRAGMENTED_SETTLE_S]


def test_refusing_the_short_way_is_not_silence(reach):  # noqa: F811
    reach(Appliance(handshake=_after(_silent, _silent, _stale, _stale)))
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "cert", "key", fragmented=None)
    assert caught.value.error_key == "error.probe_handshake_refused"


def test_one_that_refuses_every_retry_is_said_to_refuse(reach, waited):  # noqa: F811
    reach(Appliance(handshake=_after(_silent, *[_stale] * 9)))
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "cert", "key", fragmented=None)
    assert caught.value.error_key == "error.probe_handshake_refused" and not waited


@pytest.mark.parametrize("answer", [_silent, _stale], ids=["silent", "refused"])
def test_the_short_way_may_need_a_second_attempt(reach, answer):  # noqa: F811
    """The handshake that drove it off is still open on its side, and has to go first."""
    appliance = reach(Appliance(handshake=_after(_silent, _silent, answer)))
    assert probe.probe(HOST, "cert", "key", fragmented=None)["fragmented"] is True
    assert [_fragmented(kwargs) for _port, kwargs in appliance.built] == [
        False, False, True, True]


def test_failing_both_ways_reports_the_first(reach):  # noqa: F811
    reach(Appliance(handshake=lambda *_: TimeoutError("handshake timed out")))
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "cert", "key", fragmented=None)
    assert caught.value.error_key == TIMED_OUT


@pytest.mark.parametrize("failure", [ConnectionError("tlsv1 alert decode error")])
def test_an_appliance_that_refused_is_not_asked_again(reach, waited, failure):  # noqa: F811
    reach(Appliance(handshake=lambda *_: failure))
    with pytest.raises(probe.ProbeFailure):
        probe.probe(HOST, "cert", "key", fragmented=None)
    assert not waited


def test_an_owner_key_has_no_certificate_to_cut_up(reach, waited):  # noqa: F811
    reach(Appliance(handshake=lambda *_: TimeoutError("handshake timed out")))
    with pytest.raises(probe.ProbeFailure):
        probe.probe(HOST, "", "", KEY, fragmented=None)
    assert not waited


def test_an_appliance_known_to_need_it_gets_it_at_once(reach, waited):  # noqa: F811
    appliance = reach(Appliance(handshake=_drops_off))
    assert probe.probe(HOST, "cert", "key", fragmented=True)["fragmented"] is True
    assert len(appliance.built) == 1 and not waited


@pytest.mark.parametrize("silent_to, said", [
    ("/device/0", "error.probe_state_too_large"),
    ("", "error.probe_certificate_refused"),     # to everything: a refused certificate
])
def test_silence_after_connecting_is_told_apart(reach, silent_to, said):  # noqa: F811
    appliance = Appliance(handshake=_drops_off)
    ordinary = appliance.answer

    def answer(href, query):
        if href.startswith(silent_to):
            raise FragmentLimitTimeoutError(1024)
        return ordinary(href, query)

    appliance.answer = answer
    reach(appliance)
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "cert", "key", fragmented=None)
    assert caught.value.error_key == said


def test_a_session_reconnects_the_same_way(reach):  # noqa: F811
    appliance = reach(Appliance(handshake=_drops_off))
    session = Session(HOST, 51900, "cert", "key", log=lambda *_: None, fragmented=True)
    resources = asyncio.run(session.read_device0())
    assert "/power/vs/0" in resources
    assert all(_fragmented(kwargs) for _port, kwargs in appliance.built)


class _Waiting(Appliance):
    """Remembers how long it was given to send its state."""

    def __call__(self, *args, **kwargs):
        library = super().__call__(*args, **kwargs)
        ordinary = library.get

        def get(path, query=(), timeout=None):
            if path == ["device", "0"]:
                self.given = timeout
            return ordinary(path, query, timeout)

        library.get = get
        return library


@pytest.fixture
def paired(device_module, reach):  # noqa: F811
    """A device as it comes back from its store, and the appliance it talks to."""
    def make(**stored):
        appliance = reach(_Waiting(handshake=_drops_off))
        device = object.__new__(device_module.ApplianceDevice)
        device.store = {"host": HOST, "port": 51900, "serial": SERIAL, **stored}
        device.homey = device.log = device._on_notification = lambda *_: None
        device.get_store = lambda: dict(device.store)

        async def keep(key, value):
            device.store[key] = value

        async def nothing(*_):
            return None

        device.set_store_value = keep
        device._sync_settings = device.set_settings = nothing
        device._read_store()
        device._probe_args = lambda: _credentials()
        device._session = device._make_session("cert", "key")
        return device, appliance

    async def _credentials():
        return "cert", "key"

    return make


def test_a_paired_appliance_goes_on_being_reached_that_way(paired):
    device, appliance = paired(fragmented=True)

    async def run():
        assert "/power/vs/0" in await device._session.read_device0()
        assert appliance.given == 30
        found = await device.probe_here(HOST, "cert", "key", None)
        assert found["fragmented"] is True
        await device.adopt_access(found)
        await device.move_to(HOST, 51900)
        await device._session.read_device0()

    asyncio.run(run())
    assert all(_fragmented(kwargs) for _port, kwargs in appliance.built)


def test_a_repair_finds_out_again_and_keeps_the_answer(paired):
    """Or an appliance marked by mistake would be without push until it is paired anew."""
    device, appliance = paired(fragmented=True)
    appliance.handshake = lambda *_: None

    async def run():
        found = await device.probe_here(HOST, "cert", "key", None, fragmented=None)
        await device.adopt_access(found)
        await device.move_to(HOST, 51900)

    asyncio.run(run())
    assert not device._fragmented and not device.store["fragmented"]
    assert not device._session._fragmented


def test_an_owner_key_ends_it(paired):
    device, _ = paired(fragmented=True)
    asyncio.run(device.use_owner_key(KEY, HOST))
    assert not device._fragmented and not device.store["fragmented"]


def test_it_is_polled_and_never_subscribed(device_module):  # noqa: F811
    """A notification longer than the limit never arrives, and ends the session."""
    device = object.__new__(device_module.ApplianceDevice)
    device._fragmented = True
    asyncio.run(device._try_observe())     # touches nothing that is not there


def test_what_was_found_is_kept_with_the_device(driver_module, reach):  # noqa: F811
    reach(Appliance(handshake=_drops_off))
    driver = object.__new__(driver_module.ApplianceDriver)
    driver._unique_name = lambda title: title

    class Registry:
        device_class = "other"
        title = staticmethod(lambda _language: "Washer")
        capabilities = staticmethod(lambda _resources: [])
        capability_options = staticmethod(lambda *_: {})

    for fragmented, kept in ((None, True), (False, False)):
        result = {"port": 1, "serial": SERIAL, "resources": {}, "device_types": ()}
        if fragmented is None:
            result = probe.probe(HOST, "cert", "key", fragmented=None)
        store = driver._device_payload(HOST, result, Registry, "en")["store"]
        assert store.get("fragmented", False) is kept


# --- the real library ------------------------------------------------------


def test_the_real_library_offers_the_extension(monkeypatch):
    monkeypatch.undo()
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))
    server.settimeout(5)
    cert, key = mint_self_signed("12345678-1234-1234-1234-123456789abc")
    library = probe.DtlsCoapSession(
        "127.0.0.1", server.getsockname()[1],
        **session_credentials(cert, key, None, fragmented=True))

    def connect():
        with contextlib.suppress(Exception):
            library.connect()

    thread = threading.Thread(target=connect)
    thread.start()
    try:
        hello = server.recvfrom(4096)[0]
    finally:
        library.close()
        server.close()
        thread.join(10)
    assert b"\x00\x01\x00\x01\x02" in hello, "extension 1, one byte, code 2: 1024 bytes"
