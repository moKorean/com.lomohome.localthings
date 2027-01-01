"""Writes ported from the reference on 2027-01-01. None has been tried here.

What can be held without the hardware is that each is offered only where the unit
reports the field, sends only what the unit lists, and does not claim a success the
appliance did not confirm.
"""

import asyncio
import importlib
import json
import sys
import types
from pathlib import Path

import pytest

from lib.registry import appliances, courses
from lib.registry.base import ValueNotAdvertised

APP_ROOT = Path(__file__).parent.parent
OPTIONS = "x.com.samsung.da.options"

# The fields that matter from the WW11DB8B95GBU3 in issue #9.
WASHER = {
    "/st/washercourse/vs/0": {"x.com.samsung.da.st.washerMode": "Table_02_Course_21",
                              "x.com.samsung.da.st.courseTable": "Table_02"},
    "/wm/editcourse/vs/0": {
        "x.com.samsung.da.editCourseList": "EditCourseList_1C2B1B1E25263324222321662927",
        "x.com.samsung.da.fixedCourseList": "FixedCourseList_1C29"},
    "/course/vs/0": {OPTIONS: [
        "Course_21", "DetergentLevelCtrl_2", "SoftenerLevelCtrl_0",
        "SupportedDetergentLevelCtrl_00010203", "SupportedSoftenerLevelCtrl_00010203"]},
    "/washer/vs/0": {"x.com.samsung.da.detergentLevel": "1"},
}


def _spec(capability, resources=WASHER, registry=appliances.WASHER):
    spec = registry.spec_for(capability, resources)
    return spec if spec is not None and spec.applies(resources) else None


def test_the_cycles_offered_are_the_ones_the_washer_lists():
    spec = _spec("localthings_wash_cycle")
    assert spec.accepts(WASHER)[:3] == ["1c", "2b", "1b"]
    assert len(spec.accepts(WASHER)) == 14
    assert spec.write("1c", {}) == (["course", "vs", "0"], {OPTIONS: ["Course_1C"]})


@pytest.mark.parametrize("listed", [
    None, "", "EditCourseList_", "EditCourseList_1C2", "EditCourseList_ZZ", "1C2B"])
def test_a_list_that_cannot_be_read_offers_nothing(listed):
    resources = WASHER | {"/wm/editcourse/vs/0": {"x.com.samsung.da.editCourseList": listed}}
    assert appliances._selectable_cycles(resources) == []


def test_a_one_body_machine_is_not_offered_a_choice():
    both = WASHER | {"/st/dryercourse/vs/0": {
        "x.com.samsung.da.st.dryerMode": "Table_03_Course_01"}}
    assert appliances._selectable_cycles(both) == []


def test_amounts_are_read_padded_and_written_as_the_washer_writes_them():
    detergent = _spec("localthings_detergent_level")
    rep = WASHER["/course/vs/0"]
    assert detergent.read(rep, {}) == "02"
    assert _spec("localthings_softener_level").read(rep, {}) == "00"
    assert detergent.write("03", rep) == (
        ["course", "vs", "0"], {OPTIONS: ["DetergentLevelCtrl_3"]})
    with pytest.raises(ValueNotAdvertised):
        detergent.write("04", rep)


def test_dispensing_is_offered_only_where_it_is_reported():
    assert _spec("localthings_auto_detergent") is None      # this washer has no such field
    plain = WASHER | {"/course/vs/0": {OPTIONS: ["Course_21", "DetergentAlarm_Off"]}}
    assert _spec("localthings_detergent_level", plain) is None
    board = WASHER | {"/washer/vs/0": {"x.com.samsung.da.autoDetergentEnabled": "Off"}}
    spec = _spec("localthings_auto_detergent", board)
    assert spec.read(board["/washer/vs/0"], board) is False
    assert spec.write(True, {})[1] == {"x.com.samsung.da.autoDetergentEnabled": "On"}


def test_the_self_opening_door_needs_its_own_field():
    def door(field):
        return _spec("localthings_auto_door", {"/status/lock/vs/0": {field: "On"}},
                     appliances.REFRIGERATOR)

    assert door("x.com.samsung.da.ado.soundcontrol") is None   # every unit in this house
    spec = door("x.com.samsung.da.ado.devicecontrol")
    assert spec.write(False, {}) == (
        ["status", "lock", "vs", "0"], {"x.com.samsung.da.ado.devicecontrol": "Off"})


@pytest.mark.parametrize("path", sorted((APP_ROOT / "tests/fixtures").glob("refrigerator_*")),
                         ids=lambda p: p.stem)
def test_no_refrigerator_here_gains_a_door_switch(path):
    resources = json.loads(path.read_text())
    resources = resources.get("resources", resources)
    assert "localthings_auto_door" not in appliances.REFRIGERATOR.capabilities(resources)


# --- through the device ---------------------------------------------------


class _Session:
    def __init__(self, answers):
        self.answers, self.written = list(answers), []

    async def write(self, path, body):
        self.written.append((path, body))
        return {"controlResponse": {"result": True}}

    async def read_resource(self, path):
        assert path == ["st", "washercourse", "vs", "0"]
        return {"x.com.samsung.da.st.washerMode": f"Table_02_Course_{self.answers.pop(0)}"}


@pytest.fixture
def washer(monkeypatch):
    stub, runtime = types.ModuleType("homey"), types.ModuleType("homey.device")
    runtime.Device = type("Device", (), {})
    stub.device = runtime
    monkeypatch.setitem(sys.modules, "homey", stub)
    monkeypatch.setitem(sys.modules, "homey.device", runtime)
    module = importlib.import_module("lib.appliance.device")
    monkeypatch.setattr(module, "CONFIRM_WAIT_S", 0)

    def build(answers=(), resources=WASHER):
        device = object.__new__(type("Device", (module.ApplianceDevice,), {}))
        device._registry, device._resources = appliances.WASHER, json.loads(json.dumps(resources))
        device._language, device._settling, device._rereads, device.shown = "en", {}, {}, {}
        device._session, device._last_notify_at = _Session(answers), 0.0
        device.log = lambda *_: None

        async def set_value(capability, value):
            device.shown[capability] = value

        device.set_capability_value = set_value
        return device

    return build


CYCLE = "localthings_wash_cycle"


def test_a_cycle_the_washer_takes_is_shown(washer):
    device = washer(["21", "1C"])
    asyncio.run(device._write(CYCLE, "1c"))
    assert device._session.written == [(["course", "vs", "0"], {OPTIONS: ["Course_1C"]})]
    assert device.shown == {CYCLE: "1c"}


def test_a_slow_washer_is_given_a_second_look(washer):
    device = washer(["21", "21", "1C"])
    asyncio.run(device._write(CYCLE, "1c"))
    assert device.shown == {CYCLE: "1c"}


def test_a_cycle_turned_back_at_the_panel_is_not_taken_for_the_one_asked(washer):
    """The notification was lost, so the cache still holds the cycle being asked for."""
    stale = WASHER | {"/st/washercourse/vs/0": {
        "x.com.samsung.da.st.washerMode": "Table_02_Course_1C"}}
    device = washer(["21", "1C"], resources=stale)
    asyncio.run(device._write(CYCLE, "1c"))
    assert len(device._session.written) == 1


def test_a_cycle_already_on_the_panel_is_not_sent_again(washer):
    device = washer(["1C"])
    asyncio.run(device._write(CYCLE, "1c"))
    assert device._session.written == []
    assert device.shown == {CYCLE: "1c"}


def test_a_push_while_looking_does_not_send_a_held_cycle_again(washer):
    """One owner's dryer starts when it is given a cycle."""
    device = washer(["1C"])
    look = device._session.read_resource

    async def pushed(path):
        device._last_notify_at += 1
        return await look(path)

    device._session.read_resource = pushed
    asyncio.run(device._write(CYCLE, "1c"))
    assert device._session.written == []


def test_a_cycle_the_washer_drops_fails_instead_of_looking_set(washer):
    """Otherwise a Flow goes on to start the cycle on the panel (reference #9)."""
    device = washer(["21", "21", "21"])
    with pytest.raises(RuntimeError, match="did not change"):
        asyncio.run(device._write(CYCLE, "1c"))
    assert device.shown == {}


def test_a_cycle_the_washer_does_not_list_is_never_sent(washer):
    device = washer()
    with pytest.raises(RuntimeError, match="It advertises") as refused:
        asyncio.run(device._write(CYCLE, "01"))
    assert "ac_mode" not in str(refused.value)
    assert courses.WASHER_TABLE_02["1c"]["en"] in str(refused.value)
    assert device._session.written == []


def test_a_washer_that_lists_nothing_is_never_written(washer):
    device = washer(resources={k: v for k, v in WASHER.items() if "editcourse" not in k})
    with pytest.raises(RuntimeError, match="does not list"):
        asyncio.run(device._write(CYCLE, "1c"))
    assert device._session.written == []


def test_a_value_without_a_name_is_shown_as_it_is(washer):
    device = washer()
    assert device._label_value("localthings_comfort_mode", "Speed") == "Speed"
    assert device._label_value("thermostat_mode", "Cool") != "ac_mode.Cool"


def test_a_nudge_within_one_fahrenheit_degree_is_not_sent(washer):
    device = washer()

    async def holds(path):
        return dict(device._resources["/" + "/".join(path)])

    device._session.read_resource = holds
    device._registry = appliances.REFRIGERATOR
    device._resources = {"/temperature/desired/cooler/0": {
        "temperature": 37, "range": [34, 44], "units": "F"}}
    capability = next(
        c for c in device._registry.capabilities(device._resources)
        if c.startswith("target_temperature"))
    asyncio.run(device._write(capability, 3.0))
    assert device._session.written == []
    assert device.shown == {capability: 2.8}


@pytest.mark.parametrize("last,kept", [(None, False), (120.0, True)])
def test_a_power_tile_goes_only_if_it_never_showed_anything(washer, last, kept):
    device = washer(resources={"/energy/consumption/vs/0": {
        "x.com.samsung.da.instantaneousPower": "-500"}})
    wanted = device._registry.capabilities(device._resources)
    device.get_capabilities = lambda: [*wanted, "measure_power"]
    device.get_capability_value = lambda _c: last
    removed = []

    async def remove(capability):
        removed.append(capability)

    device.remove_capability = remove
    asyncio.run(device._sync_capabilities())
    assert removed == ([] if kept else ["measure_power"])
