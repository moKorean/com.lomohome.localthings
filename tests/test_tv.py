"""TVs, against the reference's dumps of them. None was ever connected here."""
# ruff: noqa: F811 — the fixtures come from av_unit

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from av_unit import (  # noqa: F401
    DI,
    MANIFEST,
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

from lib import registry
from lib.registry import tv

ROOT = Path(__file__).parent.parent
MAC = "a0:b1:c2:d3:e4:f5"
WIRED = "a0b1c2d3e4f5"
P = tv.PREFIX
INPUT, SOUND = "localthings_tv_input", "localthings_tv_sound_mode"
CHANNEL, APP = "localthings_tv_channel", "localthings_tv_app"
TV = registry._REGISTRY_BY_KEY["tv"]
REAL = {}     # the times that `air` shortens


class Set(Unit):
    """The TV of a dump, switched on and with a network address of its own."""

    def __init__(self, name="tv_ue50tu7172", mac=MAC):
        resources, types = dump(name)
        resources[tv.SWITCH] = {**resources[tv.SWITCH], "value": True}
        resources[tv.DEVICE_INFO] = {**resources[tv.DEVICE_INFO],
                                     P + "ethmac": mac, P + "wifimac": "**REDACTED**"}
        super().__init__(resources, types, silent=(tv.REMOTE,))
        self.packets = []

    def standby(self):
        self.take(tv.SWITCH, {"value": False})


@pytest.fixture
def air(av, monkeypatch):
    """`av`, with the network and the clock in between taken out."""
    from lib.av import tv as module
    REAL.update({name: getattr(module, name) for name in (
        "WAKE_S", "LOOK_AGAIN_S", "PORT_CHECK_AFTER_S", "PORT_CHECK_UNTIL_S")})

    def install(unit, woken_by=None):
        def send(macs, to):
            unit.packets.append((list(macs), list(to)))
            if woken_by is not None:
                woken_by()
            return len(macs)

        monkeypatch.setattr(module.wol, "send", send)
        return av(unit)

    monkeypatch.setattr(module, "LOOK_AGAIN_S", 0)
    monkeypatch.setattr(module, "WAKE_S", 0.3)
    monkeypatch.setattr(module, "PORT_CHECK_AFTER_S", 0.1)
    monkeypatch.setattr(module, "PORT_CHECK_UNTIL_S", 0.2)
    monkeypatch.setattr(module.discovery, "local_subnet", lambda: ("192.0.2", "192.0.2.5"))
    return install


def run(steps, **kwargs):
    async def go():
        device = await started("tv", **kwargs)
        try:
            return await steps(device)
        finally:
            await device.on_uninit()

    return asyncio.run(go())


async def polls(device, count):
    """Polls as the loop makes them, where an error is one more failure."""
    errors = []
    for _ in range(count):
        try:
            await device._poll_once()
        except Exception as exc:
            errors.append(exc)
    return errors


# --- what the dumps say ------------------------------------------------------


@pytest.mark.parametrize("name", dumps("tv"))
def test_every_tv_gets_its_controls_and_is_told_by_its_type_alone(name):
    resources, types = dump(name)
    assert registry.resolve(resources, types).name == "tv"
    assert registry.resolve(resources, ()) is None
    found = TV.capabilities({**resources, tv.REMOTE: {"href": tv.REMOTE}})
    assert found == ["onoff", "volume_set", "volume_mute", "channel_up", "channel_down",
                     INPUT, SOUND, "localthings_tv_picture_mode", CHANNEL, APP]


@pytest.mark.parametrize("name,capability,value", [
    ("tv_s90d", "onoff", False),
    ("tv_qn90a", "volume_set", 0.37),
    ("tv_kq77sc95a", "volume_mute", True),
    ("tv_ue50tu7172", CHANNEL, "4 - News 24 HD"),
    ("tv_qe65q6fna", CHANNEL, ""),                   # on HDMI
    ("tv_ue50tu7172", APP, ""),
    ("tv_qe65q6fna", SOUND, "modeSmart"),
    ("tv_qn90a", "localthings_tv_picture_mode", "modeGamePCHDR"),
])
def test_what_a_dump_reads_as(name, capability, value):
    resources, _types = dump(name)
    spec = TV.spec_for(capability, resources)
    assert spec.read(resources[spec.href], resources) == value


def test_the_last_channel_is_not_shown_while_something_else_is():
    resources, _types = dump("tv_ue50tu7172")
    resources[tv.CONTENT] = {P + "input": "webapp", P + "title": "Plex",
                             P + "subtitle": "kIciSQlYEM.plex"}
    assert TV.spec_for(CHANNEL).read(resources[tv.CHANNEL], resources) == ""
    assert TV.spec_for(APP).read(resources[tv.CONTENT], resources) == "Plex"


def test_what_is_held_is_offered_even_where_the_tv_does_not_list_it():
    resources, _types = dump("tv_kq77sc95a")
    spec = TV.spec_for("localthings_tv_picture_mode", resources)
    offered = [row["id"] for row in spec.options(resources[tv.PICTURE], resources)["values"]]
    assert offered == ["modeIntelligent", "modeGen_327705"]


def test_inputs_called_the_same_can_be_told_apart():
    resources, _types = dump("tv_qn90a")
    assert tv.modes(resources[tv.INPUT]) == {
        "dtv": "TV", "HDMI1": "PC (HDMI1)", "HDMI3": "HDMI 3", "HDMI4": "PC (HDMI4)"}


def test_every_mode_in_a_dump_is_in_the_picker_before_it_is_narrowed():
    for name in dumps("tv"):
        resources, _types = dump(name)
        for spec in TV.specs:
            if spec.capability in (INPUT, SOUND, "localthings_tv_picture_mode"):
                declared = {row["id"] for row in
                            MANIFEST["capabilities"][spec.capability]["values"]}
                assert set(tv.modes(resources[spec.href])) <= declared, (name, spec.capability)


@pytest.mark.parametrize("wanted,body", [
    ("plex", {"targetAppId": "kIciSQlYEM.plex"}),
    ("kIciSQlYEM.plex", {"targetAppId": "kIciSQlYEM.plex"}),
    ("3201512006963", {"targetAppId": "3201512006963"}),
    ("Home", {"targetAppName": "home"}),
    ("Netflix", {"targetAppName": "Netflix"}),
])
def test_apps_start_by_id_and_everything_else_by_name(wanted, body):
    resources, _types = dump("tv_ue50tu7172")
    assert tv.launch_body(resources[tv.LAUNCH], {"kIciSQlYEM.plex": "Plex"}, wanted) == {
        P + key: value for key, value in body.items()}


# --- pairing -----------------------------------------------------------------


@pytest.mark.parametrize("name", dumps("tv"))
def test_pairing(air, name):
    air(Set(name))
    result = asyncio.run(pair("tv"))["result"]
    assert (result["registry"], result["device"]["data"]["id"]) == ("tv", DI)
    assert result["device"]["class"] == "tv"
    assert {"onoff", "channel_up", INPUT} <= set(result["device"]["capabilities"])


def test_a_tv_in_standby_is_not_paired(air):
    unit = Set()
    unit.standby()
    air(unit)
    assert asyncio.run(pair("tv"))["error"] == text("error.tv_standby")


@pytest.mark.parametrize("driver", ["appliance", "soundbar"])
def test_the_other_drivers_name_this_one(air, driver):
    air(Set())
    assert asyncio.run(pair(driver))["error"] == text(
        "error.other_driver", kind="TV", driver="Samsung TV")


# --- off ---------------------------------------------------------------------


def test_a_tv_that_goes_silent_is_off_from_the_second_time(air):
    unit = Set()
    air(unit)

    async def steps(device):
        assert device.values[CHANNEL] == "4 - News 24 HD"
        unit.deaf = True
        assert len(await polls(device, 1)) == 1
        assert device.values["onoff"] is True, "one lost reply is not a TV switched off"
        assert await polls(device, 3) == []
        assert (device.values["onoff"], device.values[CHANNEL]) == (False, "")
        assert device.available is True
        unit.deaf = False
        assert await polls(device, 1) == []
        assert device.values["onoff"] is True
        assert device.values[CHANNEL] == "4 - News 24 HD"

    run(steps)


def test_a_tv_that_cannot_be_woken_is_disconnected_and_not_off(air):
    """Off would promise a switch that does nothing."""
    unit = Set(mac="00:00:00:00:00:00")
    air(unit)

    async def steps(device):
        unit.deaf = True
        assert len(await polls(device, 4)) == 4
        assert device.values["onoff"] is True
        with pytest.raises(RuntimeError) as refused:
            await device._write("onoff", True)
        assert str(refused.value) == text("error.tv_no_mac")

    run(steps)
    assert not unit.packets


def test_a_short_wake_in_standby_reads_as_off(air):
    unit = Set()
    air(unit)

    async def steps(device):
        unit.standby()
        unit.gets.clear()
        assert await polls(device, 1) == []
        assert device.values["onoff"] is False
        assert [href for href, _query in unit.gets] == [tv.SWITCH]

    run(steps)


def test_it_starts_while_the_tv_is_off(air):
    """After a restart of the app there is not even a mapping yet."""
    unit = Set()
    air(unit)

    async def steps(device):
        unit.deaf = True
        device._registry, device._on, device._resources = None, None, {}
        device._session = device._make_session("", "")
        assert len(await polls(device, 2)) == 1
        assert device.values["onoff"] is False and device.available is True

    run(steps)


def test_a_service_that_is_off_is_named_and_is_not_the_tv_being_off(air):
    unit = Set()
    air(unit)

    async def steps(device):
        del unit.resources[tv.SWITCH]       # answered with an error from now on
        errors = await polls(device, 4)
        assert len(errors) == 4
        assert device._unavailable_reason(errors[-1]) == text("error.tv_service_offline")
        assert device.values["onoff"] is True

    run(steps)


def test_a_tv_switching_off_still_says_on_for_a_moment(air):
    unit = Set()
    unit.stubborn.add(tv.SWITCH)
    air(unit)

    async def steps(device):
        await device._write("onoff", False)
        await polls(device, 1)
        assert device.values["onoff"] is False
        device._off_until = 0.0             # and if it goes on for longer, it is on
        await polls(device, 1)
        assert device.values["onoff"] is True

    run(steps)
    assert unit.sent(tv.SWITCH) == [{"value": False}]


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("breaks,key", [
    (lambda unit: unit.resources.pop(tv.SWITCH), "error.tv_service_offline"),
    (lambda unit: unit.resources.update({tv.SWITCH: {"rt": ["x"]}}), "error.tv_unclear")])
def test_turning_off_is_no_success_while_the_tv_may_be_on(air, breaks, key, known):
    """Its service can be off, or its answer empty, with a picture on the screen."""
    unit = Set()
    air(unit)

    async def steps(device):
        if not known:
            unit.standby()
            await polls(device, 1)
        breaks(unit)
        unit.refuses[tv.SWITCH] = 0x80
        with pytest.raises(RuntimeError) as refused:
            await device._write("onoff", False)
        expected = text("error.write_rejected", capability="Power", value="off")
        assert str(refused.value) == (expected if known else text(key))
        errors = await polls(device, 1)
        assert device._unavailable_reason(errors[0]) == text(key)

    run(steps)


def test_silence_to_a_turn_off_means_off_only_where_the_tv_can_be_woken(air):
    for mac, worked in ((MAC, True), ("00:00:00:00:00:00", False)):
        unit = Set(mac=mac)
        air(unit)

        async def steps(device, unit=unit, worked=worked):
            unit.deaf = True
            if worked:
                await device._write("onoff", False)
            else:
                with pytest.raises(RuntimeError) as refused:
                    await device._write("onoff", False)
                assert str(refused.value) == text("error.av_no_answer", host="192.0.2.10")
            assert device.values["onoff"] is not worked

        run(steps)


def test_a_command_right_after_switching_off_is_refused(air):
    """The TV says "on" for some seconds more and would even answer it."""
    unit = Set()
    unit.stubborn.add(tv.SWITCH)
    air(unit)

    async def steps(device):
        await device._write("onoff", False)
        # Nor is it asked: one that has gone dark by now would take 8 s over that.
        device._ask = lambda **_: pytest.fail("asked a TV that is switching off")
        with pytest.raises(RuntimeError) as refused:
            await device._write("volume_set", 0.2)
        assert str(refused.value) == text("error.tv_off")

    run(steps)
    assert not unit.sent(tv.AUDIO)


def test_a_reading_from_before_it_went_off_is_dropped(air):
    unit = Set()
    air(unit)

    async def steps(device):
        before = dict(device._resources)
        await device._write("onoff", False)
        await device._apply(before)
        assert (device.values["onoff"], device.values[CHANNEL]) == (False, "")

    run(steps)


@pytest.mark.parametrize("command", [
    lambda device: device._write("volume_set", 0.2), lambda device: device.tune("7"),
    lambda device: device.launch("home"), lambda device: device._write("channel_up", True)])
def test_nothing_but_the_switch_works_while_it_is_off(air, command):
    unit = Set()
    air(unit)

    async def steps(device):
        unit.standby()
        await polls(device, 1)
        with pytest.raises(RuntimeError) as refused:
            await command(device)
        assert str(refused.value) == text("error.tv_off")

    run(steps)
    assert not unit.posts


def test_a_tv_switched_on_by_its_remote_takes_a_command_before_the_next_poll(air):
    unit = Set()
    air(unit)

    async def steps(device):
        unit.standby()
        await polls(device, 1)
        unit.take(tv.SWITCH, {"value": True})
        await device._write("volume_set", 0.2)
        assert device.values["onoff"] is True

    run(steps)
    assert unit.sent(tv.AUDIO) == [{"volume": 20}]


# --- on ----------------------------------------------------------------------


def test_turning_on_sends_the_packet_and_is_done_once_the_tv_says_so(air):
    unit = Set()

    def wake():
        unit.deaf = False

    air(unit, woken_by=wake)

    async def steps(device):
        unit.deaf = True
        await polls(device, 2)
        await device._write("onoff", True)
        assert device.values["onoff"] is True
        assert device.store["wake_macs"] == [WIRED]

    run(steps)
    assert unit.packets == [
        ([WIRED], ["255.255.255.255", "192.0.2.255", "192.0.2.10"])]
    assert not unit.sent(tv.SWITCH)


def test_a_turn_on_nothing_comes_of_is_an_error(air):
    unit = Set()
    air(unit)

    async def steps(device):
        unit.deaf = True
        await polls(device, 2)
        with pytest.raises(RuntimeError) as refused:
            await device._write("onoff", True)
        assert str(refused.value) == text("error.tv_not_on_yet")
        assert device.values["onoff"] is False

    run(steps)
    assert unit.packets


def test_a_tv_awake_in_standby_is_switched_on_by_its_switch(air):
    """It ignores the packet then (measured by the reference on a QE85QN95A)."""
    unit = Set()
    air(unit)

    async def steps(device):
        unit.standby()
        await polls(device, 1)
        await device._write("onoff", True)
        assert device.values["onoff"] is True

    run(steps)
    assert unit.sent(tv.SWITCH) == [{"value": True}]


def test_a_tv_back_on_another_port_is_found_by_its_switch(air, monkeypatch):
    unit = Set()
    air(unit)
    from lib.av import search

    async def steps(device):
        live = 40123
        unit.handshake = lambda port, _kwargs: None if port == live else TimeoutError("x")
        await device._session.close()
        monkeypatch.setattr(search, "moved", lambda host, port, quick=False: (
            [] if port == live else [live]))
        assert await polls(device, 1) == []
        assert device.store["port"] == live and device.values["onoff"] is True

    run(steps)


def test_a_helper_that_refuses_the_key_does_not_take_the_port(air, monkeypatch):
    from smartthings_local.errors import SessionError

    from lib.av import search
    unit = Set()
    air(unit)

    async def steps(device):
        before = device._port
        unit.handshake = lambda port, _kwargs: (
            TimeoutError("x") if port == before else SessionError())
        await device._session.close()
        monkeypatch.setattr(search, "moved", lambda *_: [40123])
        await polls(device, 3)
        assert device.store["port"] == before
        assert device.values["onoff"] is False

    run(steps)


@pytest.mark.parametrize("up_after,checks,first", [
    (0, 1, []), (15, 2, []),
    (0, 1, [40000]),        # something else there, silent until the handshake runs out
])
def test_a_tv_back_on_another_port_is_found_while_it_is_turned_on(
        air, monkeypatch, up_after, checks, first):
    """In the proportions of the real thing: a port that is gone costs a whole handshake."""
    from lib.av import search
    from lib.av import tv as module
    unit, hurried = Set(), []
    air(unit)

    async def steps(device):
        unit.deaf = True
        await polls(device, 2)
        for name, seconds in REAL.items():
            monkeypatch.setattr(module, name, seconds / 25)
        began = time.monotonic()

        def up():
            return time.monotonic() - began > up_after / 25

        unit.deaf = False

        def handshake(port, _kwargs):
            if port == 40123 and up():
                return None
            time.sleep(module.HANDSHAKE_S / 25)
            return TimeoutError("x")

        unit.handshake = handshake
        await device._session.close()
        monkeypatch.setattr(search, "moved", lambda host, port, quick=False: (
            time.sleep(search.SCAN_S / 25) or hurried.append(quick) or [*first, 40123] * up()))
        await device._write("onoff", True)
        assert device.store["port"] == 40123 and hurried == [True] * checks

    run(steps)


def test_a_tv_in_standby_is_not_searched_over_and_over(air, monkeypatch):
    """Its network can answer while its service is gone, and every poll shows it as off."""
    from lib.av import search
    unit, searches = Set(), []
    air(unit)
    monkeypatch.setattr(search, "refuses", lambda host, port: port != search.STACK_PORT)
    monkeypatch.setattr(search, "find", lambda *_: searches.append(1) or [])

    async def steps(device):
        unit.deaf = True
        for _ in range(6):
            await polls(device, 1)
            if device._searching:
                await device._searching
        assert device.values["onoff"] is False
        assert len(searches) == 1

    run(steps)


def test_everything_else_is_read_right_after_it_came_on(air):
    unit = Set()
    air(unit, woken_by=lambda: setattr(unit, "deaf", False))

    async def steps(device):
        unit.deaf = True
        await polls(device, 2)
        unit.take(tv.AUDIO, {"volume": 61})
        await device._write("onoff", True)
        assert device.values[CHANNEL] == ""
        await asyncio.gather(*device._tasks)
        assert device.values[CHANNEL] == "4 - News 24 HD"
        assert device.values["volume_set"] == 0.61

    run(steps)


def test_a_turn_on_ends_when_a_poll_sees_the_tv_on(air, monkeypatch):
    unit = Set()
    air(unit)

    async def steps(device):
        unit.deaf = True
        await polls(device, 2)
        asked = []

        async def look():
            asked.append(1)
            device._on = len(asked) > 1     # as a poll does that comes in between
            return None, None

        monkeypatch.setattr(device, "_look", look)
        await device._write("onoff", True)
        assert len(asked) == 2

    run(steps)


def test_a_turn_on_of_a_tv_still_switching_off_sends_the_packet_again(air, monkeypatch):
    """The first one reaches it while it is still awake, and is ignored."""
    unit = Set()

    def wake():
        if len(unit.packets) == 2:
            unit.stubborn.clear()
            unit.deaf = False

    air(unit, woken_by=wake)

    async def steps(device):
        unit.stubborn.add(tv.SWITCH)            # says "on" until it has switched off
        await device._write("onoff", False)
        device._off_until -= 5.95               # most of the six seconds are over
        unit.deaf = True
        await device._write("onoff", True)
        assert len(unit.packets) == 2
        assert device.values["onoff"] is True

    run(steps)


def test_a_tv_that_falls_asleep_again_gets_another_packet(air):
    """It was awake in standby, took the write and then went dark without coming on."""
    unit = Set()
    unit.stubborn.add(tv.SWITCH)

    def wake():
        if len(unit.packets) == 2:
            unit.deaf = False
            unit.take(tv.SWITCH, {"value": True})

    air(unit, woken_by=wake)

    async def steps(device):
        unit.standby()
        await polls(device, 1)
        answer = unit.answer

        def then_sleep(href, query):
            if unit.sent(tv.SWITCH) and len(unit.packets) == 1:
                raise TimeoutError("asleep")
            return answer(href, query)

        unit.answer = then_sleep
        await device._write("onoff", True)
        assert len(unit.packets) == 2 and device.values["onoff"] is True

    run(steps)


def test_a_switch_that_refuses_is_not_a_tv_that_came_on(air):
    unit = Set()
    unit.refuses[tv.SWITCH] = REFUSED
    air(unit)

    async def steps(device):
        with pytest.raises(RuntimeError) as refused:
            await device._write("onoff", False)
        assert str(refused.value) == text(
            "error.write_rejected", capability="Power", value="off")
        assert device._on is True and device.values["onoff"] is True
        unit.standby()
        await polls(device, 1)
        with pytest.raises(RuntimeError) as refused:
            await device._write("onoff", True)
        assert str(refused.value) == text("error.tv_not_on_yet")
        assert device.values["onoff"] is False

    run(steps)
    assert len(unit.sent(tv.SWITCH)) > 2, "a refused write is not the last word in standby"


def test_a_turn_on_that_meets_a_refused_key_says_so(air):
    from smartthings_local.errors import SessionError
    unit = Set()
    air(unit)

    async def steps(device):
        unit.standby()
        await polls(device, 1)
        await device._session.close()
        unit.handshake = lambda *_: SessionError()
        with pytest.raises(RuntimeError) as refused:
            await device._write("onoff", True)
        assert str(refused.value) == text("error.owner_key_refused", host="192.0.2.10")
        assert device._on is None

    run(steps)


def test_a_tv_known_to_be_off_gets_the_packet_before_it_is_asked(air):
    """Asking a dark one takes 8 s."""
    unit, order = Set(), []
    air(unit, woken_by=lambda: order.append("packet") or setattr(unit, "deaf", False))

    async def steps(device):
        unit.deaf = True
        await polls(device, 2)
        ask = device._ask
        device._ask = lambda **kwargs: order.append("question") or ask(**kwargs)
        await device._write("onoff", True)

    run(steps)
    assert order[:2] == ["packet", "question"]


def test_a_lost_turn_off_is_an_error_while_the_tv_still_says_on(air):
    unit = Set()
    air(unit)

    async def steps(device):
        async def lose(*_args, **_kwargs):
            raise TimeoutError("lost")

        device._session.write = lose
        with pytest.raises(RuntimeError) as failed:
            await device._write("onoff", False)
        assert str(failed.value) == text("error.av_no_answer", host="192.0.2.10")
        assert device.values["onoff"] is True

    run(steps)


def test_a_write_in_standby_is_sent_once_and_a_handshake_is_kept_short(air):
    from lib.av import tv as module
    unit = Set()
    air(unit)

    async def steps(device):
        assert device._session.handshake_timeout == module.HANDSHAKE_S
        unit.standby()
        await polls(device, 1)
        unit.deaf = True
        assert await device._switch_on_in_standby() is False

    run(steps)
    assert unit.sent(tv.SWITCH) == [{"value": True}]


async def during_a_turn_on(device, unit, capability, value):
    """A command given while the TV has its packet and is still dark."""
    unit.deaf = True
    await polls(device, 2)
    turning_on = asyncio.create_task(device._write("onoff", True))
    while not unit.packets:
        await asyncio.sleep(0)
    command = asyncio.create_task(device._write(capability, value))
    await asyncio.sleep(0.05)
    unit.deaf = False
    await asyncio.gather(turning_on, command)


def test_a_command_waits_for_a_turn_on_under_way(air):
    unit = Set()
    air(unit)

    async def steps(device):
        await during_a_turn_on(device, unit, "volume_set", 0.2)

    run(steps)
    assert unit.sent(tv.AUDIO) == [{"volume": 20}]


def test_on_and_off_wait_for_each_other(air):
    unit = Set()
    air(unit)

    async def steps(device):
        await during_a_turn_on(device, unit, "onoff", False)
        assert device.values["onoff"] is False

    run(steps)
    assert unit.sent(tv.SWITCH) == [{"value": False}]


# --- commands ----------------------------------------------------------------


KEY = {P + "keystatus": "pressAndRelease"}


@pytest.mark.parametrize("capability,value,href,body", [
    ("volume_set", 0.07, tv.AUDIO, {"volume": 7}),
    ("volume_mute", True, tv.AUDIO, {"mute": True}),
    (INPUT, "HDMI2", tv.INPUT, {P + "currentMode": "HDMI2"}),
    (SOUND, "modeExternalGame", tv.SOUND, {P + "currentMode": "modeExternalGame"}),
    ("localthings_tv_picture_mode", "modeMovie", tv.PICTURE, {P + "currentMode": "modeMovie"}),
    ("channel_up", True, tv.REMOTE, {P + "keyvalue": "KEY_CHUP", **KEY}),
    ("channel_down", True, tv.REMOTE, {P + "keyvalue": "KEY_CHDOWN", **KEY}),
])
def test_what_a_control_sends(air, capability, value, href, body):
    unit = Set()
    air(unit)
    run(lambda device: device._write(capability, value))
    assert unit.posts == [(href, body)]


@pytest.mark.parametrize("command,href", [
    (lambda device: device._write("channel_up", True), tv.REMOTE),
    (lambda device: device.tune("7"), tv.CHANNEL),
    (lambda device: device.launch("home"), tv.LAUNCH)])
def test_a_command_is_followed_up_and_its_refusal_reported(air, command, href):
    unit = Set()
    air(unit)

    async def steps(device):
        device._rereads.clear()
        await command(device)
        assert {tv.CHANNEL, tv.CONTENT, tv.INPUT} <= set(device._rereads)
        for answer in (REFUSED, 0x85):
            unit.refuses[href] = answer
            with pytest.raises(RuntimeError) as refused:
                await command(device)
            assert str(refused.value).startswith("The appliance refused to set ")
        unit.deaf = True
        with pytest.raises(RuntimeError) as failed:
            await command(device)
        assert str(failed.value) == text("error.av_no_answer", host="192.0.2.10")

    run(steps)


def test_a_wired_tv_that_reports_only_wi_fi_is_woken_at_the_address_in_use(air):
    unit = Set(mac="00:00:00:00:00:00")
    air(unit)

    async def steps(device):
        assert "wake_macs" not in device.store
        looked_up = []

        class Arp:
            async def get_mac(self, host):
                looked_up.append(host)
                return MAC

        device.homey.arp = Arp()
        await polls(device, 2)
        assert device.store["wake_macs"] == [WIRED]
        assert looked_up == ["192.0.2.10"], "once per address is enough"

    run(steps)


def test_it_is_never_subscribed_to(air):
    unit = Set()
    air(unit)

    async def steps(device):
        await polls(device, 3)
        await device._write(INPUT, "HDMI2")

    run(steps)
    assert unit.subscribed == []


def test_an_input_the_tv_does_not_list_is_refused(air):
    unit = Set()
    air(unit)

    async def steps(device):
        with pytest.raises(RuntimeError, match="HDMI4"):
            await device._write(INPUT, "HDMI4")

    run(steps)
    assert not unit.posts


def test_the_cards_for_channels_and_apps(air):
    unit = Set()
    air(unit)

    async def steps(device):
        unit.take(tv.CONTENT, {P + "input": "webapp", P + "title": "Plex",
                               P + "subtitle": "kIciSQlYEM.plex"})
        await polls(device, 1)
        assert device.values[APP] == "Plex"
        assert device.store["known_apps"] == {"kIciSQlYEM.plex": "Plex"}

        driver = object.__new__(load("tv/driver"))
        driver.homey = type("Homey", (), {"flow": Flow(), "manifest": MANIFEST})()
        logged = []
        driver.log = lambda *args: logged.append(" ".join(map(str, args)))
        await driver.on_init()
        assert not [line for line in logged if "fail" in line]
        cards = driver.homey.flow.cards

        launch = cards["actions", "launch_tv_app"]
        names = [row["name"] for row in await launch.offers["app"]("", device=device)]
        assert names[0] == "Plex" and "home" in names
        rows = await launch.offers["app"]("You", device=device)
        assert rows == [{"name": "You"}]
        await launch.run({"device": device, "app": {"name": "Plex"}})
        tune = cards["actions", "tune_tv_channel"]
        await tune.run({"device": device, "channel": " 11-1 "})
        with pytest.raises(RuntimeError, match="BBC"):
            await tune.run({"device": device, "channel": "BBC"})
        offered = await cards["actions", "set_tv_input"].offers["value"]("", device=device)
        assert [row["name"] for row in offered] == ["TV", "HDMI 1", "HW-S61B"]
        assert await cards["conditions", "tv_app_is"].run(
            {"device": device, "value": "Plex"}) is True

    run(steps)
    assert unit.sent(tv.LAUNCH) == [{P + "targetAppId": "kIciSQlYEM.plex"}]
    assert unit.sent(tv.CHANNEL) == [{P + "channelNumber": "11-1"}]


# --- the parts on their own ----------------------------------------------------


def test_the_packet_and_where_it_goes(monkeypatch):
    from lib.av import wol
    sent = []

    class Socket:
        def __init__(self, *_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def setsockopt(self, *_):
            pass

        def sendto(self, payload, address):
            sent.append((payload, address))
            if address[0] == "10.0.0.255":
                raise OSError("no route")

    monkeypatch.setattr(wol.socket, "socket", Socket)
    monkeypatch.setattr(wol, "SPACING_S", 0)
    to = wol.targets("10.0.0.7", "192.0.2")
    assert to == ["255.255.255.255", "192.0.2.255", "10.0.0.255", "10.0.0.7"]
    assert wol.send([WIRED], to) == 9
    payload, address = sent[0]
    assert payload == b"\xff" * 6 + bytes.fromhex(WIRED) * 16 and address[1] == 9


@pytest.mark.parametrize("value,found", [
    (MAC, WIRED), ("A0-B1-C2-D3-E4-F5", WIRED), ("**REDACTED**", None), (None, None),
    ("00:00:00:00:00:00", None), ("ff:ff:ff:ff:ff:ff", None)])
def test_only_the_address_of_one_device_is_kept(value, found):
    from lib.av import wol
    assert wol.mac(value) == found


def test_the_views_are_the_appliance_drivers_own():
    result = subprocess.run([sys.executable, str(ROOT / "scripts/sync_views.py"), "--check"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout


def test_no_driver_is_missing_from_the_diagnostics():
    import api
    assert {p.parent.name for p in ROOT.glob("drivers/*/driver.compose.json")} == set(
        api.DRIVERS)
    assert json.loads((ROOT / "drivers/tv/driver.compose.json").read_text())["class"] == "tv"
