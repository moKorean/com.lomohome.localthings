"""Turbo is a fan speed of its own, and High is High (found while looking at issue #6).

Both names led to `high` and the later one won, so a board with both sent Turbo when
High was chosen and read nothing while it was really at High. None of the air
conditioners in this house has Turbo, which is how it went unnoticed. What must not
change is every board without it, so the old mapping is kept here to compare with.
"""

import asyncio
import json
from pathlib import Path

import pytest

from lib.registry import airconditioner
from lib.registry.base import NeverOffered, ValueNotAdvertised
from tests.test_ac_power_after_mode import _AirConditioner, build  # noqa: F401
from tests.test_flow_cards import _StubHomey, driver_instance  # noqa: F401

ROOT = Path(__file__).parent.parent
DUMPS = ROOT.parent / "localthings-reference" / "tests" / "fixtures"
FAN = "/wind/strength/vs/0"
CODE, CODES, NAMES = (f"x.com.samsung.da.{key}"
                      for key in ("modes", "supportedModes", "modesName"))
SPEEDS = ("auto", "low", "mid", "high", "turbo")
SPEC = airconditioner.REGISTRY.spec_for("localthings_fan_mode")


def board(*names, now="0", codes=None):
    return {CODE: now, CODES: codes or [str(i) for i in range(len(names))],
            NAMES: list(names)}


WITH_TURBO = board("Auto", "Low", "Mid", "High", "Turbo")       # and that of issue #6
WITHOUT = board("Auto", "Low", "Mid", "High")                   # and those in this house


def _fans(node):
    """Every fan resource in a dump, whichever way it is nested."""
    if isinstance(node, dict):
        if node.get("href") == FAN and node.get("rep"):
            yield node["rep"]
        for child in node.values():
            yield from _fans(child)
    elif isinstance(node, list):
        for child in node:
            yield from _fans(child)


def _corpus():
    """(name, rep) of each air conditioner dump: this house's, and the reference's."""
    ours = (ROOT / "tests/fixtures").glob("airconditioner_*.json")
    for path in sorted([*ours, *DUMPS.glob("airconditioner*_device.json")]):
        data = json.loads(path.read_text())
        rows = ([{"href": FAN, "rep": data["resources"].get(FAN)}]
                if "resources" in data else data)
        yield from ((path.stem, rep) for rep in _fans(rows))


CORPUS = list(_corpus())
TURBO = [(name, rep) for name, rep in CORPUS if "Turbo" in rep.get(NAMES, ())]
PLAIN = [(name, rep) for name, rep in CORPUS if "Turbo" not in rep.get(NAMES, ())]


def _named(rows):
    return {"argvalues": [rep for _, rep in rows], "ids": [name for name, _ in rows]}


def _before(rep):
    """What `_fan_name_to_code` gave through 1.8.0."""
    names = {"auto": "auto", "low": "low", "mid": "mid", "medium": "mid",
             "high": "high", "turbo": "high"}
    codes, given = rep.get(CODES), rep.get(NAMES)
    if not isinstance(codes, list) or not isinstance(given, list) or len(codes) != len(given):
        return {}
    return {names[name.strip().lower()]: str(code)
            for code, name in zip(codes, given, strict=True) if name.strip().lower() in names}


def _sent(speed, rep):
    """What goes to the appliance, or None when nothing does."""
    try:
        return SPEC.write(speed, rep)
    except ValueNotAdvertised:
        return None


def test_the_dumps_are_really_looked_at():
    assert any("CAC-01001" in name for name, _ in PLAIN), "the unit in this house"
    if DUMPS.is_dir():
        assert len(TURBO) >= 18         # in 17 dumps: one has two indoor units
        assert len(PLAIN) >= 10


@pytest.mark.parametrize("rep", **_named([("issue 6", WITH_TURBO), *TURBO]))
def test_high_is_high_and_turbo_is_turbo(rep):
    code_of = dict(zip(rep[NAMES], rep[CODES], strict=True))
    assert code_of["High"] != code_of["Turbo"]
    for speed, name in (("high", "High"), ("turbo", "Turbo")):
        assert SPEC.write(speed, rep) == (
            ["wind", "strength", "vs", "0"], {CODE: code_of[name]})
        assert SPEC.read({**rep, CODE: code_of[name]}, {}) == speed
    for speed in ("auto", "low", "mid"):        # these were right all along
        code = _before(rep).get(speed)
        assert _sent(speed, rep) == (
            (["wind", "strength", "vs", "0"], {CODE: code}) if code else None)


@pytest.mark.parametrize("rep", **_named([("plain", WITHOUT), *PLAIN]))
def test_a_board_without_turbo_reads_and_writes_as_before(rep):
    before = _before(rep)
    for code in [*rep.get(CODES, ()), rep.get(CODE), "99", ""]:
        was = next((speed for speed, held in before.items() if held == str(code)), None)
        assert SPEC.read({**rep, CODE: code}, {}) == was
    for speed in ("auto", "low", "mid", "high"):
        assert _sent(speed, rep) == (
            (["wind", "strength", "vs", "0"], {CODE: before[speed]})
            if speed in before else None)
    assert _sent("turbo", rep) is None


def _offered(rep) -> list:
    return [row["id"] for row in SPEC.options(rep, {}).get("values", ())]


@pytest.mark.parametrize("rep", **_named([("plain", WITHOUT), ("issue 6", WITH_TURBO), *CORPUS]))
def test_the_picker_offers_exactly_what_can_be_set(rep):
    offered = _offered(rep)
    if offered:
        assert offered == [speed for speed in SPEEDS if _sent(speed, rep)]
    # Whatever can be shown has to be in the list, or Homey may refuse the value.
    for code in rep.get(CODES, ()):
        assert SPEC.read({**rep, CODE: code}, {}) in [None, *offered]


def test_a_board_that_names_no_speed_keeps_the_whole_list():
    for rep in ({CODE: "0"}, board("Auto", "Low", codes=["0"]), board("1", "2")):
        assert SPEC.options(rep, {}) == {}


def _json(path):
    return json.loads((ROOT / ".homeycompose" / path).read_text())


def test_every_list_of_fan_speeds_says_the_same():
    """The picker per device, the one in the manifest and the three Flow cards."""
    declared = _json("capabilities/localthings_fan_mode.json")["values"]
    assert [row["id"] for row in declared] == list(SPEEDS)
    assert SPEC.options(WITH_TURBO, {})["values"] == declared
    for card, argument in (("conditions/fan_mode_is", "value"), ("actions/set_fan_mode", "value"),
                           ("actions/set_ac_settings", "fan")):
        rows = next(a["values"] for a in _json(f"flow/{card}.json")["args"]
                    if a["name"] == argument)
        assert [row["id"] for row in rows if row["id"] != "keep"] == list(SPEEDS), card
        assert rows[-1] == declared[-1], card


# --- on a device ------------------------------------------------------------


@pytest.fixture
def paired(build):  # noqa: F811
    def make(rep, language="en", takes_options=True):
        unit = _AirConditioner(power="On")
        unit.resources[FAN] = dict(rep)
        device = build(unit)
        device._language, device._applied_options, device.homey = language, {}, None
        device.get_capabilities = lambda: [
            "onoff", "localthings_ac_mode", "localthings_fan_mode"]
        device.offered, device.pushed = list(SPEEDS), 0

        async def set_options(capability, options):
            if not takes_options:
                raise RuntimeError("not on this Homey")
            if capability == "localthings_fan_mode":
                device.offered = [row["id"] for row in options["values"]]
                device.pushed += 1

        async def show(capability, value):
            if capability == "localthings_fan_mode" and value not in device.offered:
                raise ValueError(f"{value} is not one of {device.offered}")
            device.shown[capability] = value

        device.set_capability_options, device.set_capability_value = set_options, show
        return unit, device
    return make


def _push(device, rep):
    async def run():
        device._resources[FAN] = dict(rep)
        await device._apply_href(FAN)
    asyncio.run(run())
    return device.shown.get("localthings_fan_mode")


def test_a_device_offers_its_own_speeds_and_is_told_once(paired):
    _, device = paired(WITHOUT)
    assert _push(device, WITHOUT) == "auto"
    assert _push(device, {**WITHOUT, CODE: "3"}) == "high"
    assert (device.offered, device.pushed) == (["auto", "low", "mid", "high"], 1)


def test_a_speed_new_to_the_list_is_listed_before_it_is_shown(paired):
    _, device = paired(WITHOUT)
    _push(device, WITHOUT)
    assert _push(device, {**WITH_TURBO, CODE: "4"}) == "turbo"


def test_without_the_narrowed_list_the_speed_is_still_shown(paired):
    _, device = paired(WITH_TURBO, takes_options=False)
    assert _push(device, {**WITH_TURBO, CODE: "3"}) == "high"


@pytest.mark.parametrize("speed, code", [("high", "3"), ("turbo", "4")])
def test_the_speed_chosen_is_the_one_sent_and_shown(paired, speed, code):
    unit, device = paired(WITH_TURBO)
    asyncio.run(device._write("localthings_fan_mode", speed))
    assert unit.written == [(FAN, {CODE: code})]
    assert device.shown["localthings_fan_mode"] == speed


def test_a_poll_lists_a_new_speed_before_it_shows_it(paired):
    _, device = paired(WITHOUT)
    _push(device, WITHOUT)
    resources = {**device._resources, FAN: {**WITH_TURBO, CODE: "4"}}

    async def read():
        return resources

    async def nothing(*_):
        return None

    device._owner_key = object()
    device._session = type("Session", (), {"read_device0": staticmethod(read)})()
    device._identity_is_verifiable = lambda: False
    device._observable_hrefs = list
    device._sync_capabilities = device.set_available = nothing
    asyncio.run(device._read_and_apply())
    assert device.shown["localthings_fan_mode"] == "turbo"


def test_a_push_leaves_ranges_to_the_poll(paired):
    """Only the list has to be there first, and a push may not carry the whole range."""
    _, device = paired(WITHOUT)
    given = []

    async def note(capability, _options):
        given.append(capability)

    device.set_capability_options = note
    device._registry = type("Registry", (), {
        "specs": (), "capability_options": staticmethod(lambda *_: {
            "onoff": {"min": 1}, "localthings_fan_mode": {"values": []}})})()
    asyncio.run(device._apply_href(FAN))
    assert given == ["localthings_fan_mode"]


def test_a_device_being_added_gets_its_own_list(driver_instance):  # noqa: F811
    for rep, speeds in ((WITHOUT, SPEEDS[:4]), (WITH_TURBO, SPEEDS)):
        driver_instance._unique_name = lambda name: name
        payload = driver_instance._device_payload(
            "192.0.2.1", {"resources": {FAN: rep}, "serial": "x", "port": 1},
            airconditioner.REGISTRY, "en")
        options = payload["capabilitiesOptions"]["localthings_fan_mode"]
        assert [row["id"] for row in options["values"]] == list(speeds)


@pytest.mark.parametrize("rep, sent", [(WITH_TURBO, [{CODE: "4"}]), (WITHOUT, [])],
                         ids=["with turbo", "without"])
def test_the_combined_card_sets_turbo_or_says_at_once_why_not(
        paired, driver_instance, rep, sent):  # noqa: F811
    """Without the last part it asked four times, which takes ten seconds and more."""
    unit, device = paired(rep)
    asked = []

    async def listener(capability, value):
        asked.append(value)
        await device._write(capability, value)

    async def refresh():
        return None

    device.trigger_capability_listener, device.refresh_now = listener, refresh
    device.shown["localthings_ac_mode"] = "Cool"
    driver_instance.homey, driver_instance._AC_SETTLE_S = _StubHomey(), 0
    card = driver_instance._on_set_ac_settings({"device": device, "fan": "turbo"})
    if sent:
        asyncio.run(card)
    else:
        with pytest.raises(NeverOffered, match="does not support Turbo"):
            asyncio.run(card)
    assert asked == ["turbo"]
    assert [body for href, body in unit.written if href == FAN] == sent


def test_numbered_speeds_are_named_as_the_unit_names_them(paired):
    _, device = paired(board("Auto", "1", "2", "MAX", codes=["0", "31", "32", "35"]))
    with pytest.raises(NeverOffered, match="advertises: Auto, 1, 2, MAX"):
        asyncio.run(device._write("localthings_fan_mode", "high"))


@pytest.mark.parametrize("language, words", [
    ("en", "does not support Turbo. It advertises: Auto, Low, Medium, High."),
    ("ko", "터보 값을 지원하지 않습니다. 가전이 광고하는 값: 자동, 약, 중, 강."),
])
def test_turbo_on_a_board_without_it_says_why_and_sends_nothing(paired, language, words):
    """A Flow card cannot be narrowed, so this is what choosing it there comes to."""
    unit, device = paired(WITHOUT, language=language)
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(device._write("localthings_fan_mode", "turbo"))
    assert words in str(caught.value)
    assert unit.written == []
