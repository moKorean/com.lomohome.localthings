"""Soundbars, against the reference's dumps of them. None was ever connected here."""
# ruff: noqa: F811 — the fixtures come from av_unit

import asyncio
import json
import re
import threading
import time
from pathlib import Path

import pytest
from av_unit import (  # noqa: F401
    DI,
    REFUSED,
    Flow,
    Unit,
    av,
    dump,
    dumps,
    load,
    modules,
    pair,
    reach,
    started,
    text,
)

from lib import probe, registry, support

CAPABILITIES = Path(__file__).parent.parent / ".homeycompose/capabilities"
ROOT = "/sec/networkaudio/"
AUDIO, MODE = ROOT + "audio", ROOT + "mode"
SETTING, REAR = ROOT + "av/soundsetting", ROOT + "surroundspeaker"
INPUT, SOUND = "localthings_soundbar_input", "localthings_soundbar_sound_mode"
FULL = [name for name in dumps("soundbar") if name not in ("soundbar_q800a", "soundbar_q990h")]


def unit(name="soundbar_q935gh", **kwargs):
    return Unit(*dump(name), **kwargs)


def run(av, appliance, steps):
    """Pair `appliance`, start it, and hand it to `steps`."""
    av(appliance)

    async def go():
        device = await started("soundbar")
        try:
            return await steps(device)
        finally:
            await device.on_uninit()

    return asyncio.run(go())


# --- what the dumps say ------------------------------------------------------


@pytest.mark.parametrize("name", dumps("soundbar"))
def test_a_soundbar_is_told_by_its_declared_type_alone(name):
    resources, types = dump(name)
    assert registry.resolve(resources, types).name == "soundbar"
    assert registry.resolve(resources, ()) is None


@pytest.mark.parametrize("name", FULL)
def test_every_bar_has_power_volume_input_and_sound_mode(name):
    resources, _types = dump(name)
    found = registry._REGISTRY_BY_KEY["soundbar"].capabilities(resources)
    assert {"onoff", "volume_set", "volume_mute", INPUT, SOUND} <= set(found)
    assert found[0] == "onoff"


@pytest.mark.parametrize("name,capability,value", [
    ("soundbar_q700c", "onoff", False),
    ("soundbar_q935gh", "volume_set", 0.08),
    ("soundbar_s61b", INPUT, "optical"),
    ("soundbar_q935gf", INPUT, "none"),          # streaming, which it does not name
    ("soundbar_q935gh", SOUND, "AI adaptive sound"),
    ("soundbar_q990h", "localthings_soundbar_spacefit", True),
    ("soundbar_q990h", "localthings_soundbar_active_voice", False),
    ("soundbar_q990h", "localthings_soundbar_rear_position", "Rear"),
    ("soundbar_q935gh", "localthings_soundbar_active_voice", True),
    ("soundbar_q850a", "speaker_playing", False),     # on the optical input
    ("soundbar_q700c", "speaker_playing", False),     # in standby, and still "PLAYING"
    ("soundbar_q935gh", "speaker_playing", True),
])
def test_what_a_dump_reads_as(name, capability, value):
    resources, _types = dump(name)
    spec = registry._REGISTRY_BY_KEY["soundbar"].spec_for(capability, resources)
    assert spec.read(resources[spec.href], resources) == value


def test_a_setting_that_is_not_there_gives_no_capability():
    """Anything below nought is the bar saying it has no such setting."""
    reg = registry._REGISTRY_BY_KEY["soundbar"]
    found = reg.capabilities({
        SETTING: {"activevoiceamplifier": -1, "spacefitsound": 0},
        ROOT + "woofer": {"x.com.samsung.networkaudio.woofer": 0,
                          "x.com.samsung.networkaudio.connection": "off"}})
    assert found == ["localthings_soundbar_spacefit"]


def test_every_value_in_a_dump_is_in_the_picker_before_it_is_narrowed():
    """The manifest list counts until Homey takes the list of the device itself."""
    for name in FULL:
        resources, _types = dump(name)
        for spec in registry._REGISTRY_BY_KEY["soundbar"].specs:
            rep = resources.get(spec.href)
            if not rep or spec.options is None or not spec.applies(resources):
                continue
            if "values" not in (options := spec.options(rep, resources)):
                continue
            declared = {row["id"]: row["title"] for row in json.loads(
                (CAPABILITIES / f"{spec.capability}.json").read_text())["values"]}
            for row in options["values"]:
                assert declared[row["id"]] == row["title"], (name, spec.capability)


# --- pairing -----------------------------------------------------------------


def test_pairing_takes_the_key_and_knows_the_bar_by_its_device_id(av):
    av(unit())
    result = asyncio.run(pair("soundbar"))["result"]
    device = result["device"]
    assert result["registry"] == "soundbar"
    assert device["data"]["id"] == DI
    assert device["class"] == "speaker"
    assert device["store"]["read_mode"] == "per_href"
    assert device["capabilities"][0] == "onoff"


def test_it_is_not_paired_without_its_device_id(av):
    """Under its address instead, it would be somebody else after the next lease."""
    class Forgetful(Unit):
        def answer(self, href, query):
            if href == "/oic/d" and (href, query) in self.gets[:-1]:
                raise TimeoutError("lost")
            return super().answer(href, query)

    av(Forgetful(*dump("soundbar_q935gh")))
    state = asyncio.run(pair("soundbar"))
    assert "result" not in state and state["error"]


def test_each_driver_turns_away_what_belongs_to_the_other(av):
    av(unit())
    error = asyncio.run(pair("appliance"))["error"]
    assert error == text("error.other_driver", kind="Soundbar", driver="Samsung Soundbar")

    av(Unit({"/doors/vs/0": {"x.com.samsung.da.items": [
        {"x.com.samsung.da.id": "0", "x.com.samsung.da.openState": "Close"}]}},
        ("oic.d.refrigerator",)))
    error = asyncio.run(pair("soundbar"))["error"]
    assert "Samsung Appliance" in error


def test_a_certificate_is_never_offered(av):
    """The bar would not answer to one, and the minutes of trying look like a fault."""
    driver = object.__new__(load("soundbar/driver"))
    driver._language = _english
    with pytest.raises(ValueError, match="owner key"):
        asyncio.run(driver._on_probe(None, {"host": "192.0.2.1"}))


async def _english(*_):
    return "en"


# --- following it ------------------------------------------------------------


def test_it_is_read_again_and_never_subscribed_to(av):
    appliance = unit()

    async def steps(device):
        appliance.take(AUDIO, {"volume": 41})
        await device._poll_once()
        return device

    device = run(av, appliance, steps)
    assert appliance.subscribed == []
    assert device.values["volume_set"] == 0.41
    assert device.available is True and device.klass == "speaker"


def test_another_unit_at_the_address_is_not_followed(av):
    appliance = unit()

    async def steps(device):
        appliance.take("/oic/d", {"di": "9f0c1a52-7b1e-4f0a-9a63-0123456789ab"})
        with pytest.raises(RuntimeError, match=re.escape("192.0.2.10")):
            await device._poll_once()

    run(av, appliance, steps)


def test_off_is_an_answer_and_silence_is_a_lost_connection(av):
    appliance = unit()

    async def steps(device):
        appliance.take(ROOT + "switch/binary", {"value": False})
        await device._poll_once()
        assert device.values["onoff"] is False
        appliance.take(ROOT + "switch/binary", {"value": True})
        await device._poll_once()
        appliance.deaf = True
        with pytest.raises((TimeoutError, ConnectionError)):
            await device._poll_once()
        assert device.values["onoff"] is True

    run(av, appliance, steps)


def test_a_setting_that_goes_away_keeps_its_capability(av):
    """A bar drops the subwoofer in standby. Taken off, it would take its Flows along."""
    appliance = unit()

    async def steps(device):
        appliance.take(ROOT + "woofer", {"x.com.samsung.networkaudio.connection": "off"})
        for _ in range(12):
            await device._poll_once()
        assert "localthings_soundbar_woofer" in device.capabilities
        with pytest.raises(RuntimeError) as refused:
            await device._write("localthings_soundbar_woofer", 3)
        assert str(refused.value) == text("error.av_not_now", capability="Woofer level")

    run(av, appliance, steps)
    assert not appliance.posts


# --- commands ----------------------------------------------------------------


@pytest.mark.parametrize("capability,value,href,body", [
    ("onoff", False, ROOT + "switch/binary", {"value": False}),
    ("volume_set", 0.3, AUDIO, {"volume": 30}),
    ("volume_mute", True, AUDIO, {"mute": True}),
    (INPUT, "hdmi1", MODE, {"mode": "hdmi1"}),
    (SOUND, "surround", ROOT + "soundmode", {
        "x.com.samsung.networkaudio.soundmode": "surround"}),
    ("localthings_soundbar_woofer", -9, ROOT + "woofer", {
        "x.com.samsung.networkaudio.woofer": -9}),
    ("localthings_soundbar_bass", 99, ROOT + "tone", {"x.com.samsung.networkaudio.bass": 6}),
    ("localthings_soundbar_night_mode", True, ROOT + "advancedaudio", {
        "x.com.samsung.networkaudio.nightmode": 1}),
    ("localthings_soundbar_active_voice", False, SETTING, {"activevoiceamplifier": 0}),
    ("localthings_soundbar_rear_position", "Front", REAR, {
        "x.com.samsung.networkaudio.currentRearPosition": "Front"}),
])
def test_what_a_control_sends(av, capability, value, href, body):
    appliance = unit()

    async def steps(device):
        await device._write(capability, value)
        return device.values[capability]

    shown = run(av, appliance, steps)
    assert appliance.posts == [(href, body)]
    assert shown == (6 if value == 99 else value)


def test_a_change_the_bar_does_not_keep_is_an_error(av):
    appliance = unit()
    appliance.stubborn.add(MODE)

    async def steps(device):
        with pytest.raises(RuntimeError) as refused:
            await device._write(INPUT, "hdmi1")
        assert str(refused.value) == text(
            "error.av_not_kept", capability="Input", value="HDMI")
        assert device.values[INPUT] == "none"

    run(av, appliance, steps)


def test_a_value_the_bar_does_not_list_is_refused(av):
    """The manifest has the sound modes of every bar; this one has no Game."""
    appliance = unit()

    async def steps(device):
        for capability, value in ((SOUND, "game"), (INPUT, "none")):
            with pytest.raises(RuntimeError, match=r"(?i)game pro|optical"):
                await device._write(capability, value)

    run(av, appliance, steps)
    assert not appliance.posts


def test_next_track_is_sent_once_even_when_the_reply_is_lost(av):
    appliance = unit()

    async def steps(device):
        await device._write("speaker_next", True)
        appliance.deaf = True
        with pytest.raises(RuntimeError) as failed:
            await device._write("speaker_next", True)
        assert str(failed.value) == text("error.av_no_answer", host="192.0.2.10")

    run(av, appliance, steps)
    assert [body for _href, body in appliance.posts] == [{"modes": ["next"]}] * 2


PLAYBACK, TRACK = ROOT + "av/mediaPlayback", ROOT + "av/mediaTrackControl"


@pytest.mark.parametrize("capability,value,href,mode", [
    ("speaker_playing", True, PLAYBACK, "play"), ("speaker_playing", False, PLAYBACK, "pause"),
    ("speaker_next", True, TRACK, "next"), ("speaker_prev", True, TRACK, "previous")])
def test_playback_is_sent_while_there_is_something_to_play(av, capability, value, href, mode):
    appliance = unit()

    async def steps(device):
        # The status answers for the one that has to change, or nothing would be sent.
        if capability == "speaker_playing" and value:
            appliance.take(ROOT + "playback", {"x.com.samsung.networkaudio.status": "PAUSED"})
            await device._poll_once()
        await device._write(capability, value)
        assert ROOT + "av/mediaPlayback" in device._rereads or href == TRACK

    run(av, appliance, steps)
    assert appliance.posts == [(href, {"modes": [mode]})]


@pytest.mark.parametrize("change", [
    (MODE, {"mode": "optical"}),
    (ROOT + "playback", {"x.com.samsung.networkaudio.status": "IDLE"})])
def test_playback_is_refused_while_there_is_nothing_to_play(av, change):
    """The bar would acknowledge it and do nothing (HW-Q950T, reference)."""
    appliance = unit()
    appliance.take(*change)

    async def steps(device):
        for capability in ("speaker_playing", "speaker_next", "speaker_prev"):
            with pytest.raises(RuntimeError, match="not available right now"):
                await device._write(capability, True)

    run(av, appliance, steps)
    assert not appliance.posts


def test_what_a_bar_does_not_list_gives_no_capability():
    soundbar = registry._REGISTRY_BY_KEY["soundbar"]
    lists = soundbar.capabilities(dump("soundbar_q935gh")[0])
    does_not = soundbar.capabilities(dump("soundbar_s61b")[0])
    for capability in ("speaker_next", "speaker_prev", "localthings_soundbar_rear_position"):
        assert capability in lists and capability not in does_not
    unplugged, _types = dump("soundbar_q935gh")
    unplugged[REAR]["x.com.samsung.networkaudio.currentRearPosition"] = "none"
    assert "localthings_soundbar_rear_position" not in soundbar.capabilities(unplugged)


@pytest.mark.parametrize("answer", [0x85, REFUSED])
def test_a_refusal_is_put_into_words(av, answer):
    appliance = unit()
    appliance.refuses[AUDIO] = answer

    async def steps(device):
        with pytest.raises(RuntimeError) as refused:
            await device._write("volume_set", 0.5)
        assert str(refused.value) == text(
            "error.write_rejected", capability="Volume", value="0.5")

    run(av, appliance, steps)


# --- finding it again --------------------------------------------------------


def moved_to(appliance, device, live, monkeypatch):
    """The bar after a power cut: gone from where it was, and there on `live`."""
    from lib.av import search
    appliance.handshake = lambda port, _kwargs: None if port == live else TimeoutError("x")
    monkeypatch.setattr(search, "moved", lambda host, port, quick=False: (
        [] if port == live else [live]))


def test_a_bar_back_on_another_port_is_followed(av, monkeypatch):
    appliance = unit()

    async def steps(device):
        await device._session.close()
        moved_to(appliance, device, 40123, monkeypatch)
        assert await device._follow_moved_port() is True
        assert device.store["port"] == 40123
        assert appliance.waits[-1] == (40123, 5.0), "a command can be waiting for it"
        await device._poll_once()

    run(av, appliance, steps)


@pytest.mark.parametrize("failure,asked", [("silent", 2), ("refused", 1)])
def test_only_a_port_that_refuses_the_key_is_not_tried_again(av, monkeypatch, failure, asked):
    """A bar that is starting can be silent at first."""
    from smartthings_local.errors import SessionError

    from lib.av import search
    appliance = unit()

    async def steps(device):
        before, tried = device._port, []
        await device._session.close()

        def handshake(port, _kwargs):
            tried.append(port)
            return SessionError() if failure == "refused" else TimeoutError("x")

        appliance.handshake = handshake
        monkeypatch.setattr(search, "moved", lambda *_: [40123])
        for _ in range(2):
            assert await device._follow_moved_port() is False
        assert device._port == device.store["port"] == before
        assert tried == [40123] * asked

    run(av, appliance, steps)


def test_another_bar_at_the_address_is_not_followed_to_its_port(av, monkeypatch):
    appliance = unit()

    async def steps(device):
        before = device._port
        appliance.take("/oic/d", {"di": "9f0c1a52-7b1e-4f0a-9a63-0123456789ab"})
        from lib.av import search
        monkeypatch.setattr(search, "moved", lambda *_: [40123])
        assert await device._follow_moved_port() is False
        assert device._port == before

    run(av, appliance, steps)


def test_every_port_is_asked_only_when_the_old_one_is_closed(av, monkeypatch):
    """That is thousands of datagrams, and no use on a bar that is off."""
    from lib.av import device as module
    from lib.av import search
    appliance, searches, closed = unit(), [], set()
    monkeypatch.setattr(search, "refuses", lambda host, port: port in closed)
    monkeypatch.setattr(search, "find", lambda host, di, stop: searches.append(di) or [])

    async def steps(device):
        async def fail():
            await device._follow_moved_port()
            if device._searching:
                await device._searching

        old = device._port
        await fail()
        assert searches == []               # silent, so most likely off

        closed.update({old, search.STACK_PORT})
        await fail()
        assert searches == []               # on, and its service still starting

        closed.discard(search.STACK_PORT)
        await fail()
        await fail()
        assert searches == [DI]             # found nothing, so not again at once

        device._search_after = 0
        closed.add(search.STACK_PORT)
        device._gone_since = module.time.monotonic() - module.BOOT_S
        await fail()
        assert searches == [DI, DI]         # a bar that never opens that one
        left = device._search_after - module.time.monotonic()
        assert module.SEARCH_AGAIN_S < left <= 2 * module.SEARCH_AGAIN_S
        await device._poll_once()
        assert (device._searches, device._search_after) == (0, 0)

    run(av, appliance, steps)


@pytest.fixture
def lost(av, monkeypatch):
    """A bar whose port is closed, and a search that says where it is now."""
    from lib.av import search
    monkeypatch.setattr(search, "refuses", lambda host, port: port != search.STACK_PORT)

    def install(appliance, find):
        av(appliance)
        monkeypatch.setattr(search, "find", find)

    return install


def test_a_search_goes_on_by_itself_and_reads_the_bar_it_found(av, lost):
    appliance, calls = unit(), []
    release = threading.Event()

    def find(host, di, stop):
        calls.append(di)
        release.wait(5)
        return [41000]

    async def steps(device):
        lost(appliance, find)
        before = device._port
        appliance.handshake = lambda port, _kwargs: (
            None if port == 41000 else TimeoutError("x"))
        await device._session.close()
        appliance.take(AUDIO, {"volume": 66})
        assert await device._follow_moved_port() is False
        assert await device._follow_moved_port() is False
        await asyncio.sleep(0.02)
        assert calls == [DI] and device._port == before, "one search, and nobody waits for it"
        release.set()
        await device._searching
        assert device.store["port"] == 41000 and device.values["volume_set"] == 0.66
        assert device._searches == 0

    run(av, appliance, steps)


def test_a_port_that_refuses_the_key_is_no_reason_to_search_again_soon(av, lost):
    from smartthings_local.errors import SessionError
    appliance = unit()

    async def steps(device):
        lost(appliance, lambda *_: [41000])
        before = device._port
        await device._session.close()
        appliance.handshake = lambda *_: SessionError()
        for count in (1, 2, 3):
            device._search_after = 0
            await device._follow_moved_port()
            await device._searching
            assert device._searches == count
        assert device._port == before

    run(av, appliance, steps)


def test_a_bar_that_is_removed_stops_looking_and_opens_nothing(av, lost):
    appliance, stops = unit(), []

    async def steps(device):
        def find(host, di, stop):
            stops.append(stop)
            return [41000]

        lost(appliance, find)
        await device.on_uninit()
        assert device._stop_search.is_set()
        built = len(appliance.built)
        host, port = device._host, device._port
        assert await device._try_ports(host, port, [41000, 41001]) is False
        await device.move_to(host, 41000)       # one that was under way
        with pytest.raises(ConnectionError):
            await device._session.connect()
        assert len(appliance.built) == built and appliance.open == 0

    run(av, appliance, steps)


@pytest.fixture
def trying(av, monkeypatch):
    """A bar that was asked for on 41000, where the handshake hangs until `go` is set."""
    from lib.av import search

    def start(appliance, device, answer=lambda: None):
        begun, go = threading.Event(), threading.Event()

        def handshake(port, _kwargs):
            if port != 41000:
                return None
            # Both have the same source port.
            assert appliance.open == 0, "the bar's own connection is still open"
            begun.set()
            go.wait(5)
            return answer()

        appliance.handshake = handshake
        monkeypatch.setattr(search, "moved", lambda *_: [41000])
        return asyncio.create_task(device._follow_moved_port()), begun, go

    return start


@pytest.mark.parametrize("answer", [lambda: None, lambda: TimeoutError("x")])
def test_a_repair_has_the_last_word_over_a_port_being_tried(av, trying, answer):
    appliance = unit()

    async def steps(device):
        following, begun, go = trying(appliance, device, answer)
        await asyncio.to_thread(begun.wait, 5)
        repair = asyncio.create_task(device.move_to("192.0.2.77", 49155))
        await asyncio.sleep(0.02)
        go.set()
        await asyncio.gather(following, repair)
        assert (device.store["host"], device.store["port"]) == ("192.0.2.77", 49155)
        assert (device._session._host, device._session._port) == ("192.0.2.77", 49155)

    run(av, appliance, steps)


def test_a_port_found_at_the_address_before_a_repair_is_not_used(av):
    appliance = unit()

    async def steps(device):
        host, port = device._host, device._port
        await device.move_to("192.0.2.77", 49155)
        built = len(appliance.built)
        assert await device._try_ports(host, port, [41000]) is True, "worth asking again"
        assert device.store["port"] == 49155 and len(appliance.built) == built

    run(av, appliance, steps)


def test_a_port_is_not_kept_before_it_has_proved_right(av, trying):
    """The app can be stopped at any moment, and starts again with what is stored."""
    appliance = unit()

    async def steps(device):
        before = device.store["port"]
        following, begun, go = trying(appliance, device)
        await asyncio.to_thread(begun.wait, 5)
        assert device.store["port"] == device._port == before
        go.set()
        assert await following is True
        assert device.store["port"] == 41000
        assert appliance.open == 0, "the connection it was asked over is still open"

    run(av, appliance, steps)


def test_a_poll_does_not_connect_while_a_port_is_tried(av, trying):
    appliance = unit()

    async def steps(device):
        await device._session.connect()
        following, begun, go = trying(appliance, device, lambda: TimeoutError("x"))
        await asyncio.to_thread(begun.wait, 5)
        built = len(appliance.built)
        poll = asyncio.create_task(device._poll_once())
        await asyncio.sleep(0.05)
        assert len(appliance.built) == built
        go.set()
        await asyncio.gather(following, poll)
        assert len(appliance.built) == built + 1

    run(av, appliance, steps)


def test_a_bar_removed_while_a_port_is_tried_leaves_no_connection(av, trying):
    appliance = unit()

    async def steps(device):
        following, begun, go = trying(appliance, device)
        await asyncio.to_thread(begun.wait, 5)
        following.cancel()
        removing = asyncio.create_task(device.on_uninit())
        await asyncio.sleep(0.02)
        go.set()
        await asyncio.gather(following, removing, return_exceptions=True)
        await asyncio.sleep(0.05)
        assert appliance.built[-1][0] == 41000 and appliance.open == 0
        assert device.store["port"] != 41000

    run(av, appliance, steps)


def test_a_command_waits_for_a_port_being_tried(av, trying):
    appliance = unit()

    async def steps(device):
        following, begun, go = trying(appliance, device)
        await asyncio.to_thread(begun.wait, 5)
        command = asyncio.create_task(device._write("volume_set", 0.2))
        await asyncio.sleep(0.02)
        go.set()
        await asyncio.gather(following, command)
        assert appliance.built[-1][0] == 41000

    run(av, appliance, steps)
    assert appliance.sent(AUDIO) == [{"volume": 20}]


def test_two_callers_begin_one_search(av, lost):
    appliance, calls = unit(), []

    async def steps(device):
        lost(appliance, lambda *_: calls.append(1) or [])
        await asyncio.gather(device._follow_moved_port(), device._follow_moved_port())
        await device._searching
        assert calls == [1] and device._searches == 1

    run(av, appliance, steps)


def test_a_caller_in_a_hurry_does_not_try_every_port(av, monkeypatch):
    from lib.av import search
    appliance, tried = unit(), []
    monkeypatch.setattr(search, "moved", lambda *_: [41000, 41001])

    def handshake(port, _kwargs):
        tried.append(port)
        time.sleep(0.1)
        return TimeoutError("x")

    async def steps(device):
        appliance.handshake = handshake
        assert await device._follow_moved_port(within=0.05) is False
        assert tried == [41000]
        assert await device._follow_moved_port(within=0.05) is False
        assert tried == [41000, 41001], "the same one came first again"
        assert await device._follow_moved_port() is False
        assert tried == [41000, 41001, 41000, 41001]

    run(av, appliance, steps)


def test_the_id_is_compared_however_it_is_written(av, monkeypatch):
    from lib.av import search
    appliance = unit()
    monkeypatch.setattr(search, "moved", lambda *_: [40123])

    async def steps(device):
        appliance.take("/oic/d", {"di": DI.upper()})
        assert await device._follow_moved_port() is True

    run(av, appliance, steps)


@pytest.fixture
def hidden(av, monkeypatch):
    """A bar that answers on none of the usual ports, as an HW-Q990B does."""
    from lib.av import search
    live = 41000

    def install(appliance, up=True):
        av(appliance)
        appliance.handshake = lambda port, _kwargs: (
            None if port == live else ConnectionRefusedError("closed"))
        appliance.searched = []
        monkeypatch.setattr(probe, "advertised_ports", lambda host: [])
        monkeypatch.setattr(probe, "sweep_ports", lambda host: ([], [49154, 49155]))
        monkeypatch.setattr(search, "_speaking", lambda host: [])
        monkeypatch.setattr(search, "is_up", lambda host: up)
        monkeypatch.setattr(
            search, "find", lambda host, stop: appliance.searched.append(host) or [live])
        return appliance

    return install


def test_a_bar_on_an_unusual_port_is_found_for_pairing(hidden):
    appliance = hidden(unit())
    device = asyncio.run(pair("soundbar"))["result"]["device"]
    assert device["store"]["port"] == 41000
    assert appliance.searched == ["192.0.2.10"]
    assert probe.SEARCHED == {}


def test_stopping_the_app_or_removing_the_bar_stops_a_search_for_it(av, hidden, monkeypatch):
    """Each hands the search the event that it sets when it goes away."""
    from lib.av import search
    from lib.owner_key import OwnerKey
    appliance, stops = unit(), []
    driver = object.__new__(load("soundbar/driver"))
    driver._stop_search = threading.Event()

    async def steps(device):
        hidden(appliance)
        monkeypatch.setattr(search, "find", lambda host, stop: stops.append(stop) or [])
        with pytest.raises(probe.ProbeFailure):
            await device.use_owner_key(
                OwnerKey("11111111-2222-4333-8444-555555555555", "ab" * 16), "192.0.2.10")
        assert stops == [device._stop_search]
        await driver.on_uninit()
        assert driver._stop_search.is_set()

    run(av, appliance, steps)


def test_repair_finds_a_bar_on_an_unusual_port(av, hidden):
    from lib.owner_key import OwnerKey
    appliance = unit()

    async def steps(device):
        stages = []
        hidden(appliance)
        result = await device.use_owner_key(
            OwnerKey("11111111-2222-4333-8444-555555555555", "ab" * 16), "192.0.2.10",
            lambda **now: stages.append(now.get("stage")))
        assert result["port"] == device.store["port"] == 41000
        assert "search" in stages

    run(av, appliance, steps)


def test_something_that_has_just_started_to_play_can_be_skipped(av):
    appliance = unit()
    status = ROOT + "playback"
    appliance.take(status, {"x.com.samsung.networkaudio.status": "IDLE"})

    async def steps(device):
        appliance.take(status, {"x.com.samsung.networkaudio.status": "PLAYING"})
        await device._write("speaker_next", True)

    run(av, appliance, steps)
    assert appliance.posts == [(TRACK, {"modes": ["next"]})]


def test_a_bar_in_standby_is_not_playing():
    """It leaves the status of the last stream standing (HW-Q700C)."""
    resources, _types = dump("soundbar_q935gh")
    spec = registry._REGISTRY_BY_KEY["soundbar"].spec_for("speaker_playing", resources)
    assert spec.read(resources[spec.href], resources) is True
    resources[ROOT + "switch/binary"]["value"] = False
    assert spec.read(resources[spec.href], resources) is False


def test_an_address_with_nothing_there_is_not_searched(hidden):
    appliance = hidden(unit(), up=False)
    assert asyncio.run(pair("soundbar"))["error"]
    assert appliance.searched == []


def test_an_appliance_is_never_searched_for(hidden):
    appliance = hidden(unit())
    assert asyncio.run(pair("appliance"))["error"]
    assert appliance.searched == []


def test_a_bar_that_refuses_the_key_is_not_searched(hidden):
    from smartthings_local.errors import SessionError
    appliance = hidden(unit())
    appliance.handshake = lambda *_: SessionError()
    error = asyncio.run(pair("soundbar"))["error"]
    assert error == text("error.owner_key_refused", host="192.0.2.10")
    assert appliance.searched == []


# --- Flow cards --------------------------------------------------------------


def _driver():
    driver = object.__new__(load("soundbar/driver"))
    driver.homey = type("Homey", (), {})()
    driver.homey.flow = Flow()
    from av_unit import MANIFEST
    driver.homey.manifest = MANIFEST
    driver.logged = []
    driver.log = lambda *args: driver.logged.append(" ".join(map(str, args)))
    return driver


def test_the_cards_offer_what_this_bar_has_and_run(av):
    appliance = unit()

    async def steps(device):
        driver = _driver()
        await driver.on_init()
        assert not [line for line in driver.logged if "fail" in line]
        cards = driver.homey.flow.cards
        action = cards["actions", "set_soundbar_sound_mode"]
        offered = await action.offers["value"]("", device=device)
        assert [row["data"] for row in offered] == [
            "standard", "surround", "game pro", "AI adaptive sound"]
        picked = await action.offers["value"]("surr", device=device)
        assert [row["name"] for row in picked] == ["Surround"]
        await action.run({"device": device, "value": picked[0]})
        condition = cards["conditions", "soundbar_sound_mode_is"]
        assert await condition.run({"device": device, "value": picked[0]}) is True
        assert await condition.run({"device": device, "value": offered[0]}) is False
        await cards["actions", "set_soundbar_woofer"].run({"device": device, "value": 2})
        assert await cards["conditions", "soundbar_night_mode_is"].run(
            {"device": device}) is False
        return cards

    cards = run(av, appliance, steps)
    assert appliance.sent(ROOT + "soundmode") and appliance.sent(ROOT + "woofer")
    assert not [card for _kind, card in cards if "soundbar" not in card]


# --- what leaves the Homey ---------------------------------------------------


def test_a_report_hides_what_says_whose_bar_it_is():
    resources = {
        "/oic/p": {"pi": "platform", "mnmo": "HW-Q990H"},
        "/oic/d": {"di": DI, "n": "Living room"},
        ROOT + "deviceinfo": {"x.com.samsung.networkaudio.wifimac": "0011223344FF",
                              "x.com.samsung.networkaudio.zigbeeMac": "0011223344FE"},
        "/sec/tv/deviceinfo": {"x.com.samsung.tv.btmac": "0011223344FD",
                               "x.com.samsung.tv.headendid": "town"},
    }
    shown = json.dumps(support.redact(resources))
    for secret in ("platform", DI, "Living room", "0011223344", "town"):
        assert secret not in shown
    assert "HW-Q990H" in shown
