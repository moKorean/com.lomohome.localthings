"""A Family Hub commits a setpoint only on the vendor aggregate, and only whole."""

import pytest

from lib.registry import appliances


def _fridge(model: str, named: bool = False):
    def item(id_, name, desired, low, high):
        return {"x.com.samsung.da.id": id_, "x.com.samsung.da.current": desired,
                "x.com.samsung.da.desired": desired, "x.com.samsung.da.minimum": low,
                "x.com.samsung.da.maximum": high, "x.com.samsung.da.unit": "Celsius",
                **({"x.com.samsung.da.description": name} if named else {})}

    return {
        "/information/vs/0": {"x.com.samsung.da.modelNum": model},
        "/temperature/desired/cooler/0":
            {"temperature": 3.0, "units": "C", "range": [1.0, 7.0]},
        "/temperature/desired/freezer/0":
            {"temperature": -19.0, "units": "C", "range": [-23.0, -15.0]},
        "/temperatures/vs/0": {"x.com.samsung.da.items": [
            item("0", "Freezer", "-19", "-23", "-15"), item("1", "Fridge", "3", "1", "7")]}}


def test_a_family_hub_setpoint_is_written_whole_to_the_aggregate():
    """Reference #1113: a partial item is answered 4.00, and the compartment's own
    resource acknowledges a value it does not keep."""
    resources = _fridge("25K_REF_LCD_FHUB10.0|0|0")
    for capability, value, index in (("target_temperature.fridge", 4, 1),
                                     ("target_temperature.freezer", -20, 0)):
        spec = appliances.REFRIGERATOR.spec_for(capability, resources)
        rep = resources[spec.href]
        item = rep["x.com.samsung.da.items"][index]
        assert spec.read(rep, resources) == float(item["x.com.samsung.da.desired"])
        assert spec.write(value, rep) == (["temperatures", "vs", "0"], {
            "x.com.samsung.da.items": [{**item, "x.com.samsung.da.desired": str(value)}]})
        assert spec.write(50, rep) is None


@pytest.mark.parametrize("model,named", [
    ("TP2X_REF_21K|0|0", True), ("ARF-WW-M64-25-COMMON|0|0", False)])
def test_other_refrigerators_write_the_compartment_as_before(model, named):
    resources = _fridge(model, named)
    spec = appliances.REFRIGERATOR.spec_for("target_temperature.fridge", resources)
    assert spec.write(4, resources[spec.href]) == (
        ["temperature", "desired", "cooler", "0"], {"temperature": 4})
