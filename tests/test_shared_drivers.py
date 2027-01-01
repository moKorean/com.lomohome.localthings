"""What the three drivers share: the network, the source ports and the diagnostics."""
# ruff: noqa: F811 — the fixtures come from av_unit

import asyncio
import types

import pytest
from av_unit import Unit, av, dump, load, modules, pair, reach, started, text  # noqa: F401

import api
from lib import discovery, probe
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


# --- what other appliances need, where a soundbar or TV is concerned ---------

HERE = "192.0.2.10"         # where `pair` adds them


@pytest.fixture(params=["soundbar_q935gh", "tv_ue50tu7172"])
def elsewhere(request, av, monkeypatch):
    """One on another subnet than the Homey's, and the driver it belongs to."""
    monkeypatch.setattr(discovery, "local_subnet", lambda *_: ("192.168.1", "192.168.1.10"))
    resources, types_ = dump(request.param)
    kind = request.param.split("_")[0]
    if kind == "tv":
        from lib.registry import tv
        resources[tv.SWITCH] = {**resources[tv.SWITCH], "value": True}
    made = Unit(resources, types_)
    av(made)
    return kind, made


def test_one_on_another_subnet_is_added_and_read_from_a_port_of_its_own(elsewhere):
    kind, made = elsewhere

    async def steps():
        device = await started(kind)
        await device.on_uninit()

    asyncio.run(steps())
    ports = {kwargs["local_port"] for _port, kwargs in made.built}
    assert ports == {probe.local_source_port(HERE)} and min(ports) >= 51200


def test_one_that_moved_is_looked_for_on_its_own_subnet_too(elsewhere, monkeypatch):
    kind, _made = elsewhere
    swept = []

    async def sweep(subnet=None, **_):
        swept.append(subnet)
        return [("192.0.2.77", 49154)] if subnet == "192.0.2" else []

    monkeypatch.setattr(discovery, "sweep", sweep)

    async def steps():
        device = await started(kind)
        assert await device._relocate() is True
        assert device.store["host"] == device._host == "192.0.2.77"
        await device.on_uninit()

    asyncio.run(steps())
    assert swept == ["192.0.2", None]


def test_silence_from_another_subnet_says_to_check_the_router(elsewhere):
    kind, made = elsewhere
    made.handshake = lambda *_: TimeoutError("x")
    error = asyncio.run(pair(kind))["error"]
    assert error.endswith(text("error.other_subnet"))


def test_an_address_that_cannot_be_one_is_refused(elsewhere):
    kind, made = elsewhere
    with pytest.raises(ValueError, match=r"192\.0\.2 is not an address"):
        asyncio.run(pair(kind, host="192.0.2"))
    assert made.built == []


def test_short_messages_are_not_tried_with_an_owner_key(elsewhere, monkeypatch):
    """They are for the certificate. Here they would only make a dark TV take longer."""
    kind, made = elsewhere
    monkeypatch.setattr(probe.time, "sleep", lambda _s: pytest.fail("waited for a retry"))

    async def steps():
        device = await started(kind)
        made.handshake = lambda *_: TimeoutError("x")
        driver = object.__new__(load(f"{kind}/driver"))
        driver.homey, driver.log = device.homey, lambda *_: None
        driver._stop_search = device._stop_search
        made.built.clear()
        result = await driver._on_repair_host(device, {"host": HERE})
        assert result["reason"] == "probe_failed"
        assert all("auth" in kwargs for _port, kwargs in made.built)
        await device.on_uninit()

    asyncio.run(steps())
