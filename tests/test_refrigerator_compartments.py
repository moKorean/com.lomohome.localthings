"""Doors and ice makers, one each, on refrigerators that report them one by one.

No refrigerator in this house does, so the shapes come from the reference's dumps and
the readings with a door open from the reports quoted in `docs/BACKLOG.md`. What is
checked here is who is offered them, and that nothing already in use went away.
"""

import json
from pathlib import Path

import pytest

from lib.registry.appliances import REFRIGERATOR

FIXTURES = Path(__file__).parent / "fixtures"
DOORS = {"localthings_cooler_door_open": "/door/cooler/0",
         "localthings_freezer_door_open": "/door/freezer/0",
         "localthings_cvroom_door_open": "/door/cvroom/0"}
MAKERS = {"localthings_ice_maker_1": "one", "localthings_ice_maker_2": "two"}
STATE = "x.com.samsung.da.iceMaker.state"


def unit(board, doors=(), makers=(), closed="Close"):
    return {
        "/information/vs/0": {"x.com.samsung.da.modelNum": f"{board}|00000000|00"},
        "/doors/vs/0": {"x.com.samsung.da.items": [
            {"x.com.samsung.da.id": str(n), "x.com.samsung.da.openState": "Close"}
            for n in range(len(doors) or 1)]},
        **{f"/door/{door}/0": {"openState": closed} for door in doors},
        **({"/icemaker/status/vs/0": {"x.com.samsung.da.iceMaker": "On"}} if makers else {}),
        **{f"/icemaker/{name}/vs/0": {
            STATE: "On", "x.com.samsung.da.iceMaker.iceMakingStatus": "ICESTATUS_STOP"}
           for name in makers},
    }


def offered(resources):
    return set(REFRIGERATOR.capabilities(resources)) & {*DOORS, *MAKERS}


def read(resources, capability):
    spec = REFRIGERATOR.spec_for(capability, resources)
    return spec.read(resources[spec.href], resources)


@pytest.mark.parametrize("stem", [
    "convertible_cooler", "convertible_freezer", "fridge_only"])
def test_the_three_here_gain_nothing_and_lose_nothing(stem):
    dump = json.loads((FIXTURES / f"refrigerator_TP2X_REF_21K_{stem}.json").read_text())
    resources = dump.get("resources", dump)
    assert offered(resources) == set()
    assert "alarm_contact" in REFRIGERATOR.capabilities(resources)


def test_each_is_offered_only_where_its_own_resource_is():
    full = unit("TP2X_REF_20K", ("cooler", "freezer", "cvroom"), ("one", "two"))
    assert offered(full) == {*DOORS, *MAKERS}
    for capability, href in {**DOORS, **{
            name: f"/icemaker/{maker}/vs/0" for name, maker in MAKERS.items()}}.items():
        without = {k: v for k, v in full.items() if k != href}
        assert offered(without) == {*DOORS, *MAKERS} - {capability}


def test_the_combined_contact_and_switch_stay():
    full = unit("TP2X_REF_20K", ("cooler", "freezer", "cvroom"), ("one", "two"))
    assert {"alarm_contact", "localthings_ice_maker"} <= set(REFRIGERATOR.capabilities(full))
    assert read(full, "alarm_contact") is False
    full["/door/cvroom/0"]["openState"] = "Open"
    assert read(full, "alarm_contact") is True
    spec = REFRIGERATOR.spec_for("localthings_ice_maker", full)
    assert spec.write(False, {}) == (
        ["icemaker", "status", "vs", "0"], {"x.com.samsung.da.iceMaker": "Off"})


@pytest.mark.parametrize("closed", ["Close", "Closed"])
def test_a_door_is_read_from_its_own_resource(closed):
    resources = unit("TP2X_REF_20K", ("cooler", "freezer", "cvroom"), closed=closed)
    resources["/door/freezer/0"]["openState"] = "Open"
    assert {name: read(resources, name) for name in DOORS} == {
        "localthings_cooler_door_open": False,
        "localthings_freezer_door_open": True,
        "localthings_cvroom_door_open": False}


def test_a_freezer_reading_that_is_not_the_freezer_is_not_offered():
    """On a two-door TP1X_REF_21K it reads Open when the fridge alone is opened."""
    two = unit("TP1X_REF_21K", ("cooler", "freezer"))
    assert offered(two) == {"localthings_cooler_door_open"}
    two["/door/freezer/0"]["openState"] = "Open"
    assert read(two, "alarm_contact") is True, "the combined contact still uses it"
    assert offered(unit("TP1X_REF_21K", ("cooler", "freezer", "cvroom"))) == set(DOORS)
    assert offered(unit("AILITE_REF_25K", ("cooler", "freezer"))) == {
        "localthings_cooler_door_open", "localthings_freezer_door_open"}


@pytest.mark.parametrize("capability,maker", MAKERS.items())
def test_an_ice_maker_is_switched_by_itself(capability, maker):
    resources = unit("TP1X_REF_21K", makers=("one", "two"))
    resources[f"/icemaker/{maker}/vs/0"][STATE] = "Off"
    assert {name: read(resources, name) for name in MAKERS} == {
        name: name != capability for name in MAKERS}
    spec = REFRIGERATOR.spec_for(capability, resources)
    assert spec.write(True, {}) == (["icemaker", maker, "vs", "0"], {STATE: "On"})


def test_a_maker_that_left_its_state_out_keeps_its_switch():
    """Reference #876: losing the capability would take the Flows that use it along."""
    resources = unit("TP1X_REF_21K", makers=("one",))
    del resources["/icemaker/one/vs/0"][STATE]
    assert offered(resources) == {"localthings_ice_maker_1"}
    assert read(resources, "localthings_ice_maker_1") is None
