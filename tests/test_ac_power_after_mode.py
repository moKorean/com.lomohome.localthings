"""An air conditioner that switches itself on, and an off that was never sent.

Measured 2027-01-01 on an air conditioner here, over the capability values a user
sets: switched off, then given a mode two seconds later, the unit switched itself on.
This app went on believing it was off, answered 21 requests to switch it off with a
success and sent none of them, until the next scheduled poll read the truth.
"""

import asyncio
import importlib
import sys
import types

import pytest

from lib.registry import airconditioner

POWER, MODE = "x.com.samsung.da.power", "x.com.samsung.da.modes"
SETTLE_S = 0.05


class _AirConditioner:
    """Switches on when given a mode, as the unit did, and reports that by push."""

    def __init__(self, power="Off", mode="Cool"):
        self.resources = {
            "/power/vs/0": {POWER: power},
            "/mode/vs/0": {MODE: [mode], "x.com.samsung.da.supportedModes": [
                "AIComfort", "Auto", "Cool", "Dry", "Fan"]},
        }
        self.written, self.read, self.pushes, self.unreadable = [], [], True, False
        self.notify = None

    async def write(self, path, body, **_):
        href = "/" + "/".join(path)
        self.written.append((href, body))
        self.resources[href] = self.resources[href] | body
        if href == "/mode/vs/0":
            self.resources["/power/vs/0"] = {POWER: "On"}
            if self.pushes:
                self.notify("/power/vs/0", {POWER: "On"})
        return {"controlResponse": {"result": True}}

    async def read_resource(self, path, **_):
        href = "/" + "/".join(path)
        self.read.append(href)
        if self.unreadable:
            raise TimeoutError
        return dict(self.resources[href])

    @property
    def powered(self):
        return self.resources["/power/vs/0"][POWER]

    def switched(self):
        return [body[POWER] for href, body in self.written if href == "/power/vs/0"]


@pytest.fixture
def build(monkeypatch):
    stub, runtime = types.ModuleType("homey"), types.ModuleType("homey.device")
    runtime.Device = type("Device", (), {})
    stub.device = runtime
    monkeypatch.setitem(sys.modules, "homey", stub)
    monkeypatch.setitem(sys.modules, "homey.device", runtime)
    module = importlib.import_module("lib.appliance.device")
    monkeypatch.setattr(module, "WRITE_SETTLE_S", SETTLE_S)
    monkeypatch.setattr(module, "CONFIRM_WAIT_S", 0)

    def make(unit):
        device = object.__new__(type("Device", (module.ApplianceDevice,), {}))
        device._registry = airconditioner.REGISTRY
        device._resources = {href: dict(rep) for href, rep in unit.resources.items()}
        device._language, device._owner_key = "en", None
        device._settling, device._rereads, device._previous = {}, {}, {}
        device._notified, device._tasks, device._last_notify_at = set(), set(), 0.0
        device._door_timer, device._door_updates, device._door_task = None, {}, None
        device._session, unit.notify = unit, device._on_notification
        device.log = lambda *_: None
        device.shown = {"onoff": unit.powered == "On"}
        device.get_capabilities = lambda: ["onoff", "localthings_ac_mode"]
        device.get_capability_value = lambda capability: device.shown.get(capability)
        device.has_capability = lambda capability: capability in device.shown

        async def show(capability, value):
            device.shown[capability] = value

        async def quiet(*_a, **_k):
            return None

        device.set_capability_value = show
        device._trigger = quiet
        return device

    return make


async def _quiet(device):
    while device._tasks:
        await asyncio.gather(*device._tasks)
        await asyncio.sleep(0)


def test_off_reaches_a_unit_that_a_mode_switched_back_on(build):
    """The sequence as it happened: off, a mode inside the settle window, off."""
    unit = _AirConditioner(power="On", mode="Fan")
    device = build(unit)

    async def run():
        await device._write("onoff", False)
        await device._write("localthings_ac_mode", "Cool")
        assert unit.powered == "On"
        await device._write("onoff", False)

    asyncio.run(run())
    assert unit.switched() == ["Off", "Off"]
    assert unit.powered == "Off"


@pytest.mark.parametrize("pushes", [True, False], ids=["pushed", "push lost"])
def test_homey_shows_the_unit_on_soon_after_a_mode_switched_it_on(build, pushes):
    unit = _AirConditioner(power="On", mode="Fan")
    unit.pushes = pushes
    device = build(unit)

    async def run():
        await device._write("onoff", False)
        await device._write("localthings_ac_mode", "Cool")
        await asyncio.wait_for(_quiet(device), 2)

    asyncio.run(run())
    assert device.shown["onoff"] is True
    assert device._rereads == {}


def test_a_notification_dropped_while_settling_is_not_lost(build):
    """Any resource: the change is made at the unit, right after a write to it."""
    unit = _AirConditioner(power="Off")
    device = build(unit)

    async def run():
        await device._write("onoff", True)
        unit.resources["/power/vs/0"] = {POWER: "Off"}
        unit.notify("/power/vs/0", {POWER: "Off"})
        assert device.shown["onoff"] is True
        await asyncio.wait_for(_quiet(device), 2)

    asyncio.run(run())
    assert device.shown["onoff"] is False


def test_a_late_reading_does_not_undo_a_newer_write(build):
    """The reading was taken before the write and arrives after it."""
    unit = _AirConditioner(power="On")
    device = build(unit)
    take = unit.read_resource

    async def slow(path, **_):
        taken = await take(path)
        if len(unit.read) == 1:
            await device._write("onoff", False)
        return taken

    unit.read_resource = slow

    async def run():
        device._reread_later("/power/vs/0", 0)
        await asyncio.wait_for(_quiet(device), 2)

    asyncio.run(run())
    assert device.shown["onoff"] is False
    assert device._resources["/power/vs/0"][POWER] == "Off"


def test_a_value_the_unit_really_holds_is_still_not_sent(build):
    """It refuses those, which used to surface as an error nobody caused."""
    unit = _AirConditioner(power="Off")
    device = build(unit)
    asyncio.run(device._write("onoff", False))
    assert unit.written == []
    assert unit.read == ["/power/vs/0"]
    assert device.shown["onoff"] is False


def test_an_off_is_sent_when_the_unit_cannot_be_read_first(build):
    unit = _AirConditioner(power="Off")
    unit.unreadable = True
    device = build(unit)
    asyncio.run(device._write("onoff", False))
    assert unit.switched() == ["Off"]


def test_a_changed_value_costs_no_extra_read(build):
    unit = _AirConditioner(power="Off")
    device = build(unit)
    asyncio.run(device._write("onoff", True))
    assert unit.read == []


def test_an_off_is_sent_while_the_unit_is_still_coming_on(build):
    """The mode was taken and the power still reads Off: that reading is not believed."""
    unit = _AirConditioner(power="Off")
    unit.pushes = False
    device = build(unit)

    async def run():
        await device._write("localthings_ac_mode", "Fan")
        unit.resources["/power/vs/0"] = {POWER: "Off"}
        await device._write("onoff", False)

    asyncio.run(run())
    assert unit.switched() == ["Off"]


def _refusing(unit, then):
    async def refuse(path, body, **_):
        unit.written.append(("/" + "/".join(path), body))
        unit.resources["/power/vs/0"] = {POWER: then}
        return {"controlResponse": {"result": False}}

    unit.write = refuse


@pytest.mark.parametrize("ends", ["Off", "On"])
def test_a_repeat_refused_by_a_slow_unit_fails_only_if_it_is_not_met(build, ends):
    unit = _AirConditioner(power="On")
    device = build(unit)
    device._resources["/power/vs/0"] = {POWER: "Off"}
    _refusing(unit, ends)
    if ends == "Off":
        asyncio.run(device._write("onoff", False))
    else:
        with pytest.raises(RuntimeError):
            asyncio.run(device._write("onoff", False))
    assert device.shown["onoff"] is (ends == "On")


def test_a_push_during_a_reading_is_newer_than_it(build):
    unit = _AirConditioner(power="Off")
    device = build(unit)
    take = unit.read_resource

    async def slow(path, **_):
        taken = await take(path)
        if len(unit.read) == 1:
            unit.resources["/power/vs/0"] = {POWER: "On"}
            unit.notify("/power/vs/0", {POWER: "On"})
        return taken

    unit.read_resource = slow

    async def run():
        device._reread_later("/power/vs/0", 0)
        await asyncio.wait_for(_quiet(device), 2)

    asyncio.run(run())
    assert device.shown["onoff"] is True


def test_nothing_is_read_once_the_device_is_gone(build):
    unit = _AirConditioner(power="Off")
    device = build(unit)
    device._poll_task = None

    async def close():
        pass

    unit.close = close

    async def run():
        await device._write("localthings_ac_mode", "Fan")
        await device.on_uninit()
        await asyncio.sleep(SETTLE_S * 2)

    asyncio.run(run())
    assert unit.read == []
    assert unit.retired is True


@pytest.mark.parametrize("meanwhile", ["mode written", "push"])
def test_an_off_is_sent_if_something_happened_while_the_unit_was_asked(build, meanwhile):
    unit = _AirConditioner(power="Off")
    unit.pushes = False
    device = build(unit)
    take = unit.read_resource

    async def slow(path, **_):
        taken = await take(path)
        if len(unit.read) == 1:
            if meanwhile == "push":
                unit.notify("/power/vs/0", {POWER: "On"})
            else:
                await device._write("localthings_ac_mode", "Fan")
        return taken

    unit.read_resource = slow
    asyncio.run(device._write("onoff", False))
    assert unit.switched() == ["Off"]
