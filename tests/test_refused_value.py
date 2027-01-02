"""A value Homey will not take, in the middle of a poll.

Users of other apps report "Invalid enum capability (...) value: heating. Expected: ..."
where a value is set that the app does not declare. One such refusal used to fail the
whole poll. That fits all of issue #16: a washer kept every value that comes before the
dispenser amounts and none after, its Connection field was never written, and it was shown
as unreachable while Repair could reach it. Its owner has not confirmed the cause.
"""

import asyncio

import pytest
from av_unit import (  # noqa: F401
    MANIFEST,
    HomeyDevice,
    Unit,
    av,
    modules,
    reach,
    started,
)

P = "x.com.samsung.da."
COURSE = "/course/vs/0"
VOLUME = "/settings/sound/volume/vs/0"
LEVEL = "localthings_detergent_level"


@pytest.fixture
def strict(monkeypatch):
    """A Homey that refuses an enum value the manifest does not list."""
    async def set_capability_value(self, capability, value):
        declared = MANIFEST["capabilities"].get(capability.split(".")[0]) or {}
        listed = [entry["id"] for entry in declared.get("values") or ()]
        if declared.get("type") == "enum" and value not in listed:
            raise ValueError(f"Invalid enum capability ({capability}) value: {value}")
        self.values[capability] = value

    monkeypatch.setattr(HomeyDevice, "set_capability_value", set_capability_value)


def course(amount):
    return {P + "options": [f"DetergentLevelCtrl_{amount}",
                            "SupportedDetergentLevelCtrl_0001020304"]}


def washer(amount):
    """Fields and values as in the reference's dump of a WF90F53ADSA5, except for the
    fifth amount, which no dump has."""
    return Unit({
        "/information/vs/0": {P + "modelNum": "AWM-US-M64-25-WF90|0|0",
                              P + "serialNum": "0TESTSERIAL0001"},
        "/power/vs/0": {P + "power": "On"},
        "/st/washercourse/vs/0": {P + "st.washerMode": "Table_02_Course_01",
                                  P + "st.courseTable": "Table_02"},
        COURSE: course(amount),
        VOLUME: {"level": "7", "minLevel": "0", "maxLevel": "15", "resolution": "1"},
        "/washer/vs/0": {P + "waterTemperature": "Warm", P + "spinLevel": "High"},
    }, ("oic.d.washer",))


def test_one_refused_value_costs_that_value_and_nothing_else(av, strict):  # noqa: F811
    async def run():
        av(washer(4))
        device = await started("appliance")
        await device._poll_once()
        return device

    device = asyncio.run(run())
    assert device.available is True
    assert device.settings["status"] == "polling"
    assert device.values["localthings_wash_cycle"] == "01"
    assert device.values["localthings_wash_temperature"] == "Warm"
    assert device.values["localthings_sound_volume"] == 7
    assert LEVEL in device.capabilities and LEVEL not in device.values
    # Once, not at every poll, and naming what Homey would not take.
    told = [line for line in device.logged if LEVEL in line and "did not take" in line]
    assert len(told) == 1 and "'04'" in told[0]


def test_the_next_value_homey_knows_is_shown(av, strict):  # noqa: F811
    async def run():
        unit = washer(4)
        av(unit)
        device = await started("appliance")
        unit.resources[COURSE] = course(2)
        await device._poll_once()
        return device

    assert asyncio.run(run()).values[LEVEL] == "02"


def test_a_refused_push_is_logged_as_that_and_not_as_a_failed_update(av, strict):  # noqa: F811
    async def run():
        av(washer(2))
        device = await started("appliance")
        device._resources[COURSE] = course(4)
        await device._apply_href(COURSE)
        return device

    device = asyncio.run(run())
    assert device.values[LEVEL] == "02"      # the last one Homey took
    assert any("did not take" in line for line in device.logged)
    assert not any("applying pushed update" in line for line in device.logged)
