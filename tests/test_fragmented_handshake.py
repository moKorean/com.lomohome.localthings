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


def test_a_state_too_large_to_arrive_is_said(reach, monkeypatch):  # noqa: F811
    appliance = Appliance(handshake=_drops_off)

    def answer(*_):
        raise FragmentLimitTimeoutError(1024)

    appliance.answer = answer
    reach(appliance)
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "cert", "key", fragmented=None)
    assert caught.value.error_key == "error.probe_state_too_large"


def test_a_session_reconnects_the_same_way(reach):  # noqa: F811
    appliance = reach(Appliance(handshake=_drops_off))
    session = Session(HOST, 51900, "cert", "key", log=lambda *_: None, fragmented=True)
    resources = asyncio.run(session.read_device0())
    assert "/power/vs/0" in resources
    assert all(_fragmented(kwargs) for _port, kwargs in appliance.built)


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
