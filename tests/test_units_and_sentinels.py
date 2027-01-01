"""Values that arrived intact and were published as something they are not.

Each of these was reported by a user looking at a number on a tile: a refrigerator at
99 degrees (#7), a washing machine that drew no power (#3) and had used thirty-six
million litres of water (#9).
"""

import pytest

from lib.registry import airconditioner, appliances, shared
from lib.registry.base import to_celsius

OCF_FRIDGE = {
    "/temperature/current/cooler/0": {"range": [34.0, 44.0], "units": "F", "temperature": 37.0},
    "/temperature/desired/cooler/0": {"range": [34.0, 44.0], "units": "F", "temperature": 37.0},
    "/temperature/current/freezer/0": {"range": [-8.0, 5.0], "units": "F", "temperature": 0.0},
    "/temperature/desired/freezer/0": {"range": [-8.0, 5.0], "units": "F", "temperature": 0.0},
}


def _item(identifier, name, value, low, high, unit="Fahrenheit"):
    return {"x.com.samsung.da.id": identifier, "x.com.samsung.da.description": name,
            "x.com.samsung.da.desired": str(value), "x.com.samsung.da.current": str(value),
            "x.com.samsung.da.minimum": str(low), "x.com.samsung.da.maximum": str(high),
            "x.com.samsung.da.unit": unit}


VENDOR_FRIDGE = {"/temperatures/vs/0": {"x.com.samsung.da.items": [
    _item("0", "Freezer", 0, -8, 5), _item("1", "Fridge", 37, 34, 44)]}}


def _read(resources, capability):
    spec = appliances.REFRIGERATOR.spec_for(capability, resources)
    return spec.read(resources[spec.href], resources)


def _write(resources, capability, value):
    spec = appliances.REFRIGERATOR.spec_for(capability, resources)
    return spec.write(value, resources[spec.href])


@pytest.mark.parametrize("resources", [OCF_FRIDGE, VENDOR_FRIDGE], ids=["ocf", "vendor"])
def test_a_fahrenheit_refrigerator_is_published_in_celsius(resources):
    assert _read(resources, "measure_temperature.fridge") == 2.8      # shown as 37 °F
    assert _read(resources, "target_temperature.fridge") == 2.8
    assert _read(resources, "target_temperature.freezer") == -17.8
    options = appliances.REFRIGERATOR.capability_options(resources)["target_temperature.fridge"]
    assert (options["min"], options["max"], options["step"]) == (1.1, 6.7, 0.5)


def _written(payload):
    _path, body = payload
    if "temperature" in body:
        return body["temperature"]
    return int(body["x.com.samsung.da.items"][0]["x.com.samsung.da.desired"])


@pytest.mark.parametrize("resources", [OCF_FRIDGE, VENDOR_FRIDGE], ids=["ocf", "vendor"])
def test_every_degree_the_refrigerator_accepts_can_be_chosen(resources):
    """Both ways a value arrives: typed exactly, and from the slider's own steps."""
    for degrees in range(34, 45):
        assert _written(_write(resources, "target_temperature.fridge",
                               to_celsius(degrees, "F"))) == degrees
    from_slider = {
        _written(_write(resources, "target_temperature.fridge", round(1.1 + step * 0.5, 1)))
        for step in range(12)
    }
    assert from_slider == set(range(34, 45))


def test_the_range_is_checked_in_the_appliances_own_unit():
    # 37 as Celsius is inside [34, 44] and is 99 °F.
    assert _write(OCF_FRIDGE, "target_temperature.fridge", 37) is None
    assert _write(VENDOR_FRIDGE, "target_temperature.fridge", 37) is None


def test_a_celsius_refrigerator_is_untouched():
    rep = {"range": [1, 7], "units": "C", "temperature": 3}
    resources = {"/temperature/desired/cooler/0": rep}
    assert _read(resources, "target_temperature.fridge") == 3
    assert _write(resources, "target_temperature.fridge", 4.0)[1] == {"temperature": 4}
    options = appliances.REFRIGERATOR.capability_options(resources)["target_temperature.fridge"]
    assert (options["min"], options["max"], options["step"]) == (1, 7, 1)


def test_a_fahrenheit_air_conditioner_converts_both_ways():
    item = _item("0", "Temperature", 70, 47, 86) | {"x.com.samsung.da.increment": "1.0"}
    rep = {"x.com.samsung.da.items": [item]}
    assert airconditioner._read_target_temp(rep, {}) == 21.1
    assert airconditioner._setpoint_options(rep, {})["max"] == 30
    body = airconditioner._write_target_temp(24, rep)[1]
    assert body["x.com.samsung.da.items"][0]["x.com.samsung.da.desired"] == "75.0"


# --- power ----------------------------------------------------------------


def _energy(**fields):
    return {shared.HREF_ENERGY: {f"x.com.samsung.da.{k}": v for k, v in fields.items()}}


def _offers_power(resources):
    return any(s.capability == "measure_power" and s.applies(resources) for s in shared.ENERGY)


def test_an_appliance_without_a_wattmeter_is_not_given_a_power_tile():
    assert not _offers_power(_energy(instantaneousPower="-500", cumulativePower="1"))
    assert _offers_power(_energy(instantaneousPower="0"))
    assert _offers_power(_energy(instantaneousPower="93"))


def test_kilowatts_are_published_as_watts():
    resources = _energy(instantaneousPower="1.034000", instantaneousPowerUnit="KW")
    assert shared.read_power_watts(resources[shared.HREF_ENERGY], resources) == 1034.0


@pytest.mark.parametrize("power,fields,expected", [
    ({"/power/0": {"value": False}}, {"capacity": "7"}, 0.0),
    ({"/power/vs/0": {"x.com.samsung.da.power": "Off"}}, {"capacity": "7"}, 0.0),
    ({"/power/0": {"value": True}}, {"capacity": "7"}, 640.0),
    ({}, {"capacity": "7"}, 640.0),
    ({"/power/vs/0": {"x.com.samsung.da.power": "Off"},        # heating hot water
      "/power/dhw/vs/0": {"x.com.samsung.da.power": "On"}}, {"capacity": "7"}, 640.0),
    ({"/power/0": {"value": False}}, {}, 640.0),     # standby draw elsewhere is real
])
def test_only_the_kit_that_keeps_a_stale_reading_is_zeroed(power, fields, expected):
    resources = _energy(instantaneousPower="640", **fields) | power
    assert shared.read_power_watts(resources[shared.HREF_ENERGY], resources) == expected


def test_an_air_conditioners_placeholder_is_not_a_wattage():
    resources = _energy(instantaneousPower="65278")
    for registry in (airconditioner.REGISTRY, shared):
        specs = registry.specs if registry is not shared else shared.ENERGY
        [spec] = [s for s in specs if s.capability == "measure_power"]
        assert spec.read(resources[shared.HREF_ENERGY], resources) is None
        off = resources | {"/power/0": {"value": False}}
        assert spec.read(off[shared.HREF_ENERGY], off) == 0.0


# --- water ----------------------------------------------------------------


def test_water_is_counted_in_millilitres_and_published_in_litres():
    spec = shared.WATER_METER[0]
    assert spec.read({"x.com.samsung.da.cumulativeWater": "36292300"}, {}) == 36292.3
    assert spec.read({}, {}) is None


# --- alarms ---------------------------------------------------------------


@pytest.mark.parametrize("item,expected", [
    ({"code": "F-Alarm", "state": "none"}, "none"),
    ({"code": "F-Alarm", "state": "Created"}, "F-Alarm"),
    ({"code": "DA_SAC_E_E000", "state": "Created"}, "none"),
    ({"code": "DA_SAC_E_E101", "state": "Created"}, "DA_SAC_E_E101"),
    ({"code": "4", "triggeredTime": "0000-00-00T00:00:00"}, "none"),
    ({"code": "CT_E", "triggeredTime": "2026-08-06T10:00:00"}, "CT_E"),
])
def test_a_slot_that_is_not_firing_is_not_an_alarm(item, expected):
    rep = {"x.com.samsung.da.items": [{f"x.com.samsung.da.{k}": v for k, v in item.items()}]}
    assert shared.read_active_alarm(rep, {}) == expected

