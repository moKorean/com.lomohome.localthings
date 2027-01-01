"""What the three drivers share: the network, the source ports and the diagnostics."""
# ruff: noqa: F811 — the fixtures come from av_unit

import asyncio
import types

import pytest
from av_unit import load, modules, reach  # noqa: F401

import api
from lib.const import DRIVERS


class Paired:
    def __init__(self, name, host, **values):
        self.name, self.host, self.values = name, host, values
        self._resources = {"/x": {"volume": 1}}

    def get_name(self):
        return self.name

    def get_store(self):
        return {"host": self.host, "serial": f"serial of {self.name}"}

    def get_data(self):
        return {"id": f"serial of {self.name}"}

    def get_available(self):
        return True

    def get_capabilities(self):
        return list(self.values)

    def get_capability_value(self, capability):
        return self.values[capability]


def house(broken=()):
    devices = {
        "appliance": [Paired("Fridge", "192.0.2.1", onoff=True)],
        "soundbar": [Paired("Bar", "192.0.2.2", speaker_track="SECRET", volume_set=0.3)],
        "tv": [Paired("TV", "192.0.2.3", localthings_tv_app="SECRET",
                      localthings_tv_channel="")]}

    def get_driver(driver_id):
        if driver_id in broken:
            raise RuntimeError("not loaded")
        return types.SimpleNamespace(get_devices=lambda: devices[driver_id])

    return types.SimpleNamespace(
        drivers=types.SimpleNamespace(get_driver=get_driver))


def driver(driver_id, homey):
    made = object.__new__(load(f"{driver_id}/driver"))
    made.homey, made.log = homey, lambda *_: None
    made.get_devices = homey.drivers.get_driver(driver_id).get_devices
    return made


@pytest.mark.parametrize("driver_id", DRIVERS)
def test_each_driver_knows_what_the_others_have_paired(modules, driver_id):
    """Or a search would connect to a paired TV and take its connection away."""
    hosts, serials = driver(driver_id, house())._paired_identity()
    assert hosts == {"192.0.2.1", "192.0.2.2", "192.0.2.3"}
    assert "serial of Bar" in serials


def test_a_driver_that_fails_leaves_the_others_known(modules):
    hosts, _serials = driver("appliance", house(broken=("tv",)))._paired_identity()
    assert hosts == {"192.0.2.1", "192.0.2.2"}


def test_two_drivers_do_not_connect_to_one_address_at_once(modules):
    async def go():
        homey, seen = house(), []
        async with driver("appliance", homey)._turn("192.0.2.9"):
            async def wait():
                async with driver("tv", homey)._turn(
                        "192.0.2.9", lambda stage: seen.append(stage)):
                    seen.append("in")

            waiting = asyncio.create_task(wait())
            async with driver("tv", homey)._turn("192.0.2.8"):
                await asyncio.sleep(0)
            assert seen == ["waiting"]
        await waiting
        assert seen == ["waiting", "in"]

    asyncio.run(go())


def test_one_driver_that_fails_does_not_hide_the_devices_of_the_others():
    homey = house(broken=("soundbar",))
    report = api._device_report(homey)
    assert [entry["name"] for entry in report[1:]] == ["Fridge", "TV"]
    assert report[0] == "unavailable: soundbar: RuntimeError: not loaded"
    found = asyncio.run(api.resources(homey))
    assert {"Fridge", "TV"} <= set(found)
    assert "not loaded" in found["error-0"]
    read = asyncio.run(api.read_resource(homey, path="/oic/d"))
    assert "Fridge" in read and "not loaded" in read["error-0"]


def test_the_diagnostics_do_not_say_what_somebody_watches_or_hears():
    report = {entry["name"]: entry["values"] for entry in api._device_report(house())}
    assert report["Bar"] == {"speaker_track": "<redacted>", "volume_set": 0.3}
    assert report["TV"] == {"localthings_tv_app": "<redacted>", "localthings_tv_channel": ""}
