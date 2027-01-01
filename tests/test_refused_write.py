"""A setting the appliance refuses has to say so in words (issues #2, #4 and #6).

An air conditioner in Dry mode answered every fan speed with 4.00, and the user was
shown `POST /wind/strength/vs/0 -> 4.00`. The list it advertises is no help: in every
dump taken in Dry mode it still names all its speeds. So the speeds stay, and the
refusal names the mode. A washing machine whose Smart Control is off refuses to start,
and that one is fixed at the machine.
"""

import asyncio

import pytest

from lib.registry import appliances
from lib.session import Session, WriteRefused
from tests.test_ac_power_after_mode import _AirConditioner, build  # noqa: F401
from tests.test_session_recovery import FakeCoapSession, build_session

BAD_REQUEST = 0x80   # 4.00
FAN = "/wind/strength/vs/0"


def _refusing(unit, answer):
    """`unit`, answering every write with `answer`: an exception or a body."""
    async def write(*_a, **_k):
        if isinstance(answer, Exception):
            raise answer
        return answer

    unit.write = write
    return unit


REFUSALS = [
    WriteRefused(f"POST {FAN} -> 4.00"),
    {"controlResponse": {"result": False}},
]


@pytest.fixture
def air_conditioner(build):  # noqa: F811
    def make(answer, mode="Dry", language="en"):
        unit = _refusing(_AirConditioner(power="On", mode=mode), answer)
        unit.resources[FAN] = {
            "x.com.samsung.da.modes": "0",
            "x.com.samsung.da.supportedModes": ["0", "1", "2", "3", "4"],
            "x.com.samsung.da.modesName": ["Auto", "Low", "Mid", "High", "Turbo"]}
        device = _like_homey(build(unit))
        device._language = language
        device.shown["localthings_ac_mode"] = mode
        return device
    return make


def _like_homey(device):
    """Homey raises for a capability the device was not given, rather than saying None."""
    def value(capability):
        if capability not in device.shown:
            raise LookupError(f"No capability found with ID: {capability}")
        return device.shown[capability]

    device.get_capability_value = value
    device.has_capability = lambda capability: capability in device.shown
    return device


def _failure(device, capability, value) -> str:
    with pytest.raises(Exception) as caught:
        asyncio.run(device._write(capability, value))
    return str(caught.value)


def test_a_refused_request_has_its_own_error(monkeypatch):
    session = build_session(monkeypatch, [FakeCoapSession(code=BAD_REQUEST)])
    with pytest.raises(WriteRefused, match=r"4\.00"):
        asyncio.run(session.write(["wind", "strength", "vs", "0"], {"x": 1}))
    assert issubclass(WriteRefused, ConnectionError)
    assert Session.write_accepted({})


@pytest.mark.parametrize("answer", REFUSALS, ids=["4.00", "result False"])
@pytest.mark.parametrize("language, mode", [("en", "Dry"), ("ko", "제습")])
def test_a_fan_speed_refused_in_dry_mode_names_the_mode(
        air_conditioner, answer, language, mode):
    text = _failure(air_conditioner(answer, language=language), "localthings_fan_mode", "low")
    assert mode in text
    assert "POST" not in text and "4.00" not in text


def test_a_refused_mode_does_not_blame_the_mode(air_conditioner):
    text = _failure(air_conditioner(REFUSALS[0]), "localthings_ac_mode", "Cool")
    assert "Dry" not in text and "POST" not in text


def test_an_appliance_that_did_not_answer_is_not_called_a_refusal(air_conditioner):
    with pytest.raises(TimeoutError):
        asyncio.run(air_conditioner(TimeoutError("silence"))._write(
            "localthings_fan_mode", "low"))


@pytest.mark.parametrize("smart_control, said", [(False, True), (True, False), (None, False)])
@pytest.mark.parametrize("language, words", [("en", "Smart Control"), ("ko", "스마트 제어")])
def test_a_washer_with_smart_control_off_says_where_to_turn_it_on(
        build, smart_control, said, language, words):  # noqa: F811
    unit = _refusing(_AirConditioner(), WriteRefused("POST /operational/state/vs/0 -> 4.00"))
    unit.resources["/operational/state/vs/0"] = {"x.com.samsung.da.state": "Ready"}
    device = _like_homey(build(unit))
    device._registry, device._language = appliances.WASHER, language
    device.shown = {"localthings_smart_control": smart_control}
    text = _failure(device, "localthings_cycle_control", "start")
    assert (words in text) is said
    assert "POST" not in text
