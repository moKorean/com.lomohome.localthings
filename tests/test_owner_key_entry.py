"""Connecting with an owner key the user entered.

No appliance here takes one, so the library session is a fake answering the way the
reference's reports describe. What can be settled without hardware is that an appliance
without a key is reached exactly as before, and that the key goes nowhere but the store.
The key and identity below are invented.
"""

import asyncio
import importlib
import json
import sys
import types
from pathlib import Path

import cbor2
import pytest
from smartthings_local.errors import (
    HandshakeRefusedError,
    PeerInitiatedHandshakeError,
    SessionError,
    SessionResetError,
)

from lib import per_href, probe, registry, support
from lib import session as session_module
from lib.owner_key import OwnerKey
from lib.session import Session

ROOT = Path(__file__).parent.parent
HOST = "192.0.2.10"
SERIAL = "0TESTSERIAL0001"
IDENTITY = "11111111-2222-4333-8444-555555555555"
SECRET = "ab" * 16
KEY = OwnerKey(IDENTITY, SECRET)
INFO = "/information/vs/0"
BATCH = {INFO: {"x.com.samsung.da.serialNum": SERIAL},
         "/power/vs/0": {"x.com.samsung.da.power": "On"}}


class Appliance:
    """Stands in for DtlsCoapSession; one instance is one appliance."""

    def __init__(self, resources=BATCH, *, device0="batch", handshake=None, silent=()):
        self.resources, self.device0 = dict(resources), device0
        self.handshake = handshake or (lambda port, kwargs: None)
        self.resets, self.lost, self.busy = set(), {}, {}
        self.silent, self.built, self.gets, self.open = set(silent), [], [], 0

    def __call__(self, host, port, **kwargs):
        self.built.append((port, kwargs))
        outer = self

        class Library:
            def connect(self):
                failure = outer.handshake(port, kwargs)
                if failure is not None:
                    raise failure
                outer.open += 1

            def start_reader(self):
                pass

            def pace(self):
                pass

            def close(self):
                outer.open -= 1

            def get(self, path, query=(), timeout=None):
                href = "/" + "/".join(path)
                outer.gets.append((href, tuple(query)))
                return outer.answer(href, tuple(query))

        return Library()

    def answer(self, href, query):
        if href == "/device/0":
            if self.device0 == "missing":
                return 0x84, b""
            if self.device0 == "batch" or (query and self.device0 == "batch on request"):
                return 0x45, cbor2.dumps(
                    [{"href": h, "rep": r} for h, r in self.resources.items()])
            if query:
                raise TimeoutError("no answer")
            return 0x45, cbor2.dumps([{"href": h, "rt": ["x"]} for h in self.resources])
        if href == "/oic/res":
            return 0x45, cbor2.dumps([{"di": "x", "links": [
                {"href": h} for h in (*self.resources, *self.silent, "/oic/sec/doxm")]}])
        if href in self.resets:
            raise SessionResetError()
        if self.busy.get(href, 0) > 0:
            self.busy[href] -= 1
            return 0xA3, b""
        if self.lost.get(href, 0) > 0:
            self.lost[href] -= 1
            raise TimeoutError("lost")
        if href in self.silent:
            raise TimeoutError("no answer")
        if href in self.resources:
            return 0x45, cbor2.dumps(self.resources[href])
        return 0x84, b""


@pytest.fixture
def reach(monkeypatch):
    def install(appliance, ports=(51900,)):
        monkeypatch.setattr(probe, "advertised_ports", lambda host: list(ports))
        monkeypatch.setattr(probe, "sweep_ports", lambda host: ([], []))
        monkeypatch.setattr(probe, "speaks_dtls", lambda host, port: True)
        monkeypatch.setattr(probe, "legacy_bridge_open", lambda host, **_: False)
        monkeypatch.setattr(probe, "DtlsCoapSession", appliance)
        monkeypatch.setattr(session_module, "DtlsCoapSession", appliance)
        return appliance

    return install


# --- an appliance without a key --------------------------------------------


def test_without_a_key_the_probe_is_what_it_was(reach):
    appliance = reach(Appliance())
    result = probe.probe(HOST, "cert", "key")
    assert set(result) == {"port", "serial", "resources", "device_types"}
    assert appliance.built == [(51900, {
        "cert_pem": "cert", "key_pem": "key", "local_port": probe.local_source_port(HOST, 0)})]
    assert appliance.gets == [("/device/0", ()), ("/oic/d", ())]


def test_without_a_key_no_second_way_of_connecting_or_reading_is_tried(reach):
    appliance = reach(Appliance(handshake=lambda *_: TimeoutError("x")))
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "cert", "key")
    assert caught.value.error_key == "error.probe_handshake_timeout"
    assert len(appliance.built) == 1

    appliance = reach(Appliance(device0="links"))
    assert probe.probe(HOST, "cert", "key")["resources"] == {}
    assert appliance.gets == [("/device/0", ()), ("/oic/d", ())]


def test_without_a_key_the_session_is_what_it_was(reach):
    appliance = reach(Appliance())
    session = Session(HOST, 51900, "cert", "key", log=lambda *_: None)
    assert asyncio.run(session.read_device0()) == BATCH
    _port, arguments = appliance.built[0]
    arguments.pop("on_notification")
    assert arguments == {
        "cert_pem": "cert", "key_pem": "key", "local_port": probe.local_source_port(HOST, 0)}
    assert appliance.gets == [("/device/0", ())]


# --- the probe with a key --------------------------------------------------


@pytest.mark.parametrize("device0,mode", [
    ("batch", None), ("batch on request", per_href.READ_BATCH_QUERY),
    ("links", per_href.READ_PER_HREF), ("missing", per_href.READ_PER_HREF)])
def test_the_probe_finds_how_this_appliance_is_read(reach, device0, mode):
    appliance = reach(Appliance(device0=device0))
    result = probe.probe(HOST, "", "", KEY)
    assert result["resources"] == BATCH
    assert (result["read_mode"], result["serial"]) == (mode, SERIAL)
    assert result["ephemeral_source_port"] is False
    assert not {"cert_pem", "key_pem"} & set(appliance.built[0][1])
    assert appliance.open == 0


def test_an_appliance_ignoring_the_fixed_source_port_gets_another(reach):
    reach(Appliance(handshake=lambda _port, kwargs:
                    None if kwargs["local_port"] is None else TimeoutError("x")))
    assert probe.probe(HOST, "", "", KEY)["ephemeral_source_port"] is True


@pytest.mark.parametrize("afterwards", [TimeoutError("x"), HandshakeRefusedError()])
def test_a_refused_key_is_named_whatever_the_next_source_port_gets(reach, afterwards):
    """A broken-off handshake is tried from other ports, which say less about the key."""
    tried = []

    def handshake(_port, kwargs):
        tried.append(kwargs["local_port"])
        if kwargs["local_port"] != probe.local_source_port(HOST):
            return afterwards
        refused = SessionError()
        refused.__cause__ = ConnectionError("DTLS backend failed")
        return refused

    reach(Appliance(handshake=handshake))
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "", "", KEY)
    assert caught.value.error_key == "error.owner_key_refused"
    assert None not in tried  # the key was answered, so the source port was not ignored


@pytest.mark.parametrize("failure,key,attempts", [
    (SessionError(), "error.owner_key_refused", 2),
    (TimeoutError("x"), "error.owner_key_no_answer", 4),
    (HandshakeRefusedError(), "error.probe_handshake_refused", None),
])
def test_a_failed_key_says_what_is_known_and_never_the_key(reach, failure, key, attempts):
    appliance = reach(Appliance(handshake=lambda *_: failure), ports=(51900, 51901))
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "", "", KEY)
    assert caught.value.error_key == key
    if attempts:
        assert len(appliance.built) == attempts
    assert SECRET not in f"{caught.value} {caught.value.params}"
    assert IDENTITY not in f"{caught.value} {caught.value.params}"


def test_too_few_answers_are_not_taken_for_an_appliance(reach):
    reach(Appliance(device0="links", silent=[f"/x/{n}" for n in range(5)]))
    with pytest.raises(probe.ProbeFailure) as caught:
        probe.probe(HOST, "", "", KEY)
    assert caught.value.error_key == "error.owner_key_unreadable"


def test_resources_holding_other_peoples_secrets_are_not_read():
    listed = ["/power/vs/0", "/oic/sec/cred", "/oic/sec/doxm", "/EasySetupResURI",
              "/sec/accesspointlist", "/sec/tv/appdata/x", "/device/0", "/oic/d", 7, None]
    links = [{"href": h} for h in listed]
    assert per_href.readable_hrefs(links) == ["/power/vs/0"]
    assert per_href.readable_hrefs([{"di": "x", "links": links}]) == ["/power/vs/0"]
    assert per_href.readable_hrefs({"links": links}) == []


# --- the session, one resource at a time -----------------------------------


def _per_href_session(**kwargs):
    return Session(HOST, 51900, "", "", log=lambda *_: None, owner_key=KEY,
                   read_mode=per_href.READ_PER_HREF, **kwargs)


def test_later_rounds_read_the_identity_and_what_is_shown(reach):
    appliance = reach(Appliance({**BATCH, "/mode/vs/0": {"a": 1}}, device0="links"))

    async def run():
        session = _per_href_session(ephemeral_port=True)
        assert set(await session.read_device0()) == {*BATCH, "/mode/vs/0"}
        session.interest = {"/power/vs/0"}
        appliance.gets.clear()
        appliance.resources["/power/vs/0"] = {"x.com.samsung.da.power": "Off"}
        rep = (await session.read_device0())["/power/vs/0"]
        assert rep == {"x.com.samsung.da.power": "Off"}
        assert [href for href, _ in appliance.gets] == [INFO, "/power/vs/0"]
        appliance.gets.clear()
        for _ in range(session_module.PER_HREF_FULL_EVERY):
            await session.read_device0()
        assert [h for h, _ in appliance.gets].count("/mode/vs/0") == 1

    asyncio.run(run())
    assert appliance.built[0][1]["local_port"] is None


@pytest.mark.parametrize("fault", ["lost", "busy"])
def test_a_lost_reply_is_made_up_for(reach, fault):
    """A resource missing from the first read used to be missing until a restart."""
    appliance = reach(Appliance(device0="links"))

    async def run(losses):
        setattr(appliance, fault, dict(losses))
        session = _per_href_session()
        session.interest = set()
        first = set(await session.read_device0())
        before = bool(session.missing)
        await session.read_device0()
        return first, before, set(await session.read_device0()), bool(session.missing)

    everything = set(BATCH)
    assert asyncio.run(run({"/power/vs/0": 1})) == (everything, False, everything, False)
    assert asyncio.run(run({"/power/vs/0": 2})) == ({INFO}, True, everything, False)
    with pytest.raises(ConnectionError):     # which appliance it is cannot be a guess
        asyncio.run(run({INFO: 2}))


def test_one_resource_that_resets_does_not_cost_the_others(reach):
    appliance = reach(Appliance({**BATCH, "/bad/0": {"a": 1}}, device0="links"))
    appliance.resets = {"/bad/0"}
    assert probe.probe(HOST, "", "", KEY)["resources"] == BATCH

    async def run():
        session = _per_href_session()
        await session.read_device0()
        appliance.resets = {"/bad/0", "/power/vs/0"}
        built = len(appliance.built)
        assert await session.read_device0() == BATCH
        assert len(appliance.built) == built

    asyncio.run(run())


def test_nothing_is_removed_for_a_resource_that_has_not_answered(modules):
    removed = []

    async def remove(capability):
        removed.append(capability)

    device = _paired(modules, KEY.to_store())
    device._registry = types.SimpleNamespace(
        capabilities=lambda _resources: ["a"],
        specs=[types.SimpleNamespace(capability="b", href="/b/0")])
    device._resources = {}
    device.get_capabilities = lambda: ["a", "b"]
    device.get_capability_value = lambda _capability: None
    device.remove_capability = remove
    device._session._missing = {"/b/0"}
    asyncio.run(device._sync_capabilities())
    assert removed == []
    device._session._missing = {"/x/0"}
    asyncio.run(device._sync_capabilities())
    assert removed == ["b"]


def test_an_appliance_that_goes_quiet_fails_the_round(reach):
    appliance = reach(Appliance({**BATCH, **{f"/x/{n}/0": {"n": n} for n in range(6)}},
                                device0="links"))

    async def run():
        session = _per_href_session()
        await session.read_device0()
        appliance.silent = {h for h in appliance.resources if h.startswith("/x/")}
        appliance.gets.clear()
        with pytest.raises(TimeoutError):
            await session.read_device0()
        assert len(appliance.gets) < 8, "every one of them was waited for"

    asyncio.run(run())


def test_a_replaced_session_does_not_reconnect(reach):
    appliance = reach(Appliance())
    session = Session(HOST, 51900, "c", "k", log=lambda *_: None)
    session.retired = True
    with pytest.raises(ConnectionError):
        asyncio.run(session.read_device0())
    assert appliance.built == []


# --- the device ------------------------------------------------------------


@pytest.fixture
def modules(monkeypatch):
    """lib.appliance.device and .driver with the runtime's `homey` stubbed."""
    stub = types.ModuleType("homey")
    monkeypatch.setitem(sys.modules, "homey", stub)
    for name, cls in (("device", "Device"), ("driver", "Driver")):
        module = types.ModuleType(f"homey.{name}")
        setattr(module, cls, type(cls, (), {}))
        setattr(stub, name, module)
        monkeypatch.setitem(sys.modules, f"homey.{name}", module)
    device = importlib.import_module("lib.appliance.device")
    driver = importlib.import_module("lib.appliance.driver")

    async def nothing(*_):
        return ""

    async def english(*_):
        return "en"

    monkeypatch.setattr(device.compat, "setting_get", nothing)
    monkeypatch.setattr(device.compat, "ui_language", english)
    monkeypatch.setattr(device.compat, "remember_ui_language", nothing)
    return types.SimpleNamespace(device=device.ApplianceDevice,
                                 driver=driver.ApplianceDriver)


def _paired(modules, store=None, serial=SERIAL):
    class Paired(modules.device):
        def __init__(self):
            self.homey, self.logged = None, []
            self.store = {"host": HOST, "port": 49154, "serial": serial, **(store or {})}
            self.writes_allowed = 99
            self._host, self._port, self._serial = HOST, 49154, serial
            self._language = "en"
            self._owner_key = OwnerKey.from_store(self.store)
            self._read_mode = self.store.get("read_mode")
            self._session = self._make_session("cert", "key")

        def get_store(self):
            return self.store       # the live one: whether Homey copies is unknown

        def get_name(self):
            return "unit"

        def get_available(self):
            return True

        async def set_store_value(self, key, value):
            self.writes_allowed -= 1
            if self.writes_allowed == -1:
                raise RuntimeError(f"cannot store {value}")
            self.store[key] = value

        async def _sync_settings(self):
            pass

        def log(self, *args):
            self.logged.append(" ".join(map(str, args)))

    return Paired()


def test_a_key_that_works_is_kept_and_used(reach, modules):
    reach(Appliance(device0="links"))
    device = _paired(modules)
    old = device._session
    asyncio.run(device.use_owner_key(KEY, "192.0.2.77"))
    assert device.store == {
        "host": "192.0.2.77", "port": 51900, "serial": SERIAL,
        "owner_identity": IDENTITY, "owner_key": SECRET,
        "read_mode": "per_href", "ephemeral_source_port": False}
    assert old.retired and device._session is not old
    assert asyncio.run(device._session.read_device0()) == BATCH
    assert SECRET not in "".join(device.logged)


@pytest.mark.parametrize("had", [None, OwnerKey(IDENTITY[:-1] + "9", "cd" * 16)])
@pytest.mark.parametrize("case", ["refused", "another appliance", 0, 1, 2, 3])
def test_a_key_that_does_not_work_changes_nothing(reach, modules, case, had):
    """The numbers are the store write that fails, counted from nought."""
    resources = {INFO: {"x.com.samsung.da.serialNum": "SOMEONE-ELSE"}} \
        if case == "another appliance" else BATCH
    reach(Appliance(resources, handshake=lambda *_:
                    SessionError() if case == "refused" else None))
    device = _paired(modules, {**had.to_store(), "read_mode": None,
                               "ephemeral_source_port": False} if had else None)
    if isinstance(case, int):
        device.writes_allowed = case
    before, session, key = dict(device.store), device._session, device._owner_key
    with pytest.raises((ValueError, probe.ProbeFailure)) as caught:
        asyncio.run(device.use_owner_key(KEY, HOST))
    assert {k: v for k, v in device.store.items() if v is not None} == {
        k: v for k, v in before.items() if v is not None}
    assert device._owner_key is key and device._session is session
    assert SECRET not in f"{caught.value}{caught.value.__cause__}{device.logged}"


def test_an_appliance_with_a_key_is_followed_without_certificate_or_serial(
        reach, modules):
    """A Family Hub takes a new port at every start, and its key proves which it is."""
    reach(Appliance({"/power/vs/0": {"x.com.samsung.da.power": "On"}}), ports=(55092,))
    device = _paired(modules, KEY.to_store(), serial=f"{HOST}:49154")
    assert asyncio.run(device._follow_moved_port()) is True
    assert device.store["port"] == 55092

    keyless = _paired(modules, serial=f"{HOST}:49154")
    assert asyncio.run(keyless._follow_moved_port()) is False


@pytest.mark.parametrize("failure,refused", [
    (HandshakeRefusedError(), True), (PeerInitiatedHandshakeError(), True),
    (TimeoutError("x"), False), (SessionError(), False)])
def test_a_refused_handshake_is_not_called_unreachable(modules, failure, refused):
    """With what the library raises: its messages no longer name the alert."""
    cause = _paired(modules).known_cause(failure)
    assert (cause is not None and "refusing new connections" in cause) is refused


@pytest.mark.parametrize("was_open", [True, False])
def test_a_failed_probe_here_gives_the_session_back(reach, modules, was_open):
    """Closed for the probe, it would push nothing until the next poll."""
    appliance = reach(Appliance())
    device = _paired(modules)

    async def run():
        if was_open:
            await device._session.read_device0()
        failures = [TimeoutError("x")]
        appliance.handshake = lambda *_: failures.pop() if failures else None
        with pytest.raises(probe.ProbeFailure):
            await device.probe_here(HOST, "cert", "key", None)
        return device._session.connected

    assert asyncio.run(run()) is was_open


def test_every_door_resource_is_kept_current(reach, modules):
    """The contact is open while any of them is, so one read only now and then would
    hold it open long after the door was shut."""
    doors = {**FRIDGE, "/door/cooler/0": {"openState": "Open"}}
    appliance = reach(Appliance(doors, device0="links"))
    device = _paired(modules, {**KEY.to_store(), "read_mode": "per_href"})
    shown = {}

    async def nothing(*_, **_k):
        return None

    async def show(capability, value):
        shown[capability] = value

    async def run():
        device.get_capabilities = lambda: ["alarm_contact", "localthings_cooler_door_open"]
        device._applied_options, device._previous, device._registry = {}, {}, None
        device._settling = {}
        device.set_capability_value = show
        device.get_capability_value = shown.get
        for name in ("set_available", "_sync_capabilities", "_sync_capability_options",
                     "_sync_device_class"):
            setattr(device, name, nothing)
        await device._read_and_apply()
        assert shown["alarm_contact"] is True
        appliance.resources["/door/cooler/0"] = {"openState": "Close"}
        await device._read_and_apply()
        assert shown["alarm_contact"] is False
        device._resources["/door/cooler/0"] = {"openState": "Open"}
        await device._apply_href("/door/cooler/0")
        assert shown == {"alarm_contact": True, "localthings_cooler_door_open": True}

    asyncio.run(run())


@pytest.mark.parametrize("store", [None, KEY.to_store()], ids=["certificate", "key"])
@pytest.mark.parametrize("order", [1, -1])
def test_the_contact_closes_whichever_door_resource_says_so_last(modules, store, order):
    """Watching one door more must not hold the combined contact open behind it."""
    doors = {"/doors/vs/0": lambda state: {"x.com.samsung.da.items": [
                 {"x.com.samsung.da.id": "0", "x.com.samsung.da.openState": state}]},
             "/door/cooler/0": lambda state: {"openState": state}}
    device, shown = _paired(modules, store), {}

    async def show(capability, value):
        shown[capability] = value

    async def run():
        device.get_capabilities = lambda: ["alarm_contact", "localthings_cooler_door_open"]
        device._previous, device._settling, device._tasks = {}, {}, set()
        device._rereads = {}
        device._notified, device._resources = set(), dict(FRIDGE)
        device._registry = registry.resolve(FRIDGE)
        device.set_capability_value, device.get_capability_value = show, shown.get
        for state, expected in (("Open", True), ("Close", False)):
            for href in list(doors)[::order]:
                device._on_notification(href, doors[href](state))
                await asyncio.gather(*device._tasks)
            assert shown == {"alarm_contact": expected,
                             "localthings_cooler_door_open": expected}

    asyncio.run(run())


def test_the_freezer_door_waits_for_the_resource_it_depends_on(modules):
    removed = []

    async def remove(capability):
        removed.append(capability)

    device = _paired(modules, KEY.to_store())
    device._registry = types.SimpleNamespace(capabilities=lambda _r: [], specs=[])
    device._resources = {}
    device.get_capabilities = lambda: ["localthings_freezer_door_open"]
    device.remove_capability = remove
    device._session._missing = {"/door/cvroom/0"}
    asyncio.run(device._sync_capabilities())
    assert removed == []


def test_only_a_refused_key_is_reported_as_one(modules):
    device = _paired(modules, KEY.to_store())
    assert "refused the owner key" in device._unavailable_reason(SessionError())
    assert "refused the owner key" not in device._unavailable_reason(TimeoutError("x"))
    assert "owner key" not in _paired(modules)._unavailable_reason(SessionError())


# --- the views' handlers ---------------------------------------------------


class View:
    def __init__(self):
        self.handlers = {}

    def set_handler(self, name, handler):
        self.handlers[name] = handler

    async def key(self, **data):
        return await self.ask(
            "owner_key_start",
            **{"host": HOST, "identity": IDENTITY, "key": SECRET, **data})

    async def ask(self, name, **data):
        return await self.collect(await self.handlers[name](data))

    async def collect(self, state):
        while state["running"]:
            await asyncio.sleep(0.01)
            state = await self.handlers["job_status"]({"attempt": state["attempt"]})
        return state


@pytest.fixture
def driver(modules):
    instance = object.__new__(modules.driver)
    instance.homey = types.SimpleNamespace(manifest={"version": "0"})
    instance.logged = []
    instance.log = lambda *args: instance.logged.append(" ".join(map(str, args)))
    instance.get_devices = lambda: []
    return instance


FRIDGE = {
    INFO: {"x.com.samsung.da.serialNum": SERIAL,
           "x.com.samsung.da.modelNum": "25K_REF_LCD_FHUB10.0|00000000|00"},
    "/doors/vs/0": {"x.com.samsung.da.items": [
        {"x.com.samsung.da.id": "0", "x.com.samsung.da.openState": "Close"}]},
}


async def _add(driver):
    view = View()
    await driver.on_pair(view)
    return await view.ask("probe", host=HOST)


def test_pairing_with_a_key_needs_no_certificate(reach, driver, monkeypatch):
    monkeypatch.setattr(sys.modules[type(driver).__module__], "_OUTCOME_KEPT_S", 0.05)
    reach(Appliance(FRIDGE, device0="links"))

    async def run():
        view = View()
        await driver.on_pair(view)
        first = await view.handlers["owner_key_start"](
            {"host": HOST, "identity": IDENTITY, "key": SECRET})
        state = await view.collect(first)
        ask = {"attempt": first["attempt"]}
        assert await view.handlers["job_status"](ask) == state, "one lost answer lost it all"
        await asyncio.sleep(0.1)
        again = await view.handlers["job_status"](ask)
        assert again == {"running": False}, \
            "the outcome holds the key and is still there long after it was collected"
        return state

    state = asyncio.run(run())
    store = state["result"]["device"]["store"]
    assert state["result"]["registry"] == "refrigerator"
    assert (store["owner_key"], store["read_mode"]) == (SECRET, "per_href")
    del state["result"]["device"]["store"]
    assert SECRET not in json.dumps(state) + "".join(driver.logged)


def test_an_appliance_paired_with_the_certificate_stores_nothing_new(
        reach, driver, monkeypatch):
    async def pems():
        return "cert", "key"

    monkeypatch.setattr(driver, "_credentials", pems)
    reach(Appliance(FRIDGE))
    result = asyncio.run(_add(driver))["result"]
    assert set(result["device"]["store"]) == {"host", "port", "serial"}


@pytest.mark.parametrize("wrong,words", [
    ({"identity": "me"}, "UUID"), ({"key": "zz" * 16}, "hexadecimal"),
    ({"key": SECRET[:-1]}, "hexadecimal"), ({"identity": None}, "UUID")])
def test_a_malformed_entry_is_named_before_anything_connects(reach, driver, wrong, words):
    appliance = reach(Appliance())

    async def run():
        view = View()
        await driver.on_pair(view)
        await view.key(**wrong)

    with pytest.raises(ValueError) as caught:
        asyncio.run(run())
    assert words in str(caught.value)
    assert not [v for v in wrong.values() if v and v in str(caught.value)]
    assert appliance.built == []


def test_an_unsupported_appliance_gives_a_report_without_the_key(reach, driver):
    reach(Appliance({INFO: BATCH[INFO], "/tv/vs/0": {"a": "b"}}))

    async def run():
        view = View()
        await driver.on_pair(view)
        return await view.key()

    state = asyncio.run(run())
    assert state["result"]["recognised"] is False
    assert SECRET not in json.dumps(state) and IDENTITY not in json.dumps(state)


def test_an_appliance_that_wants_a_key_is_offered_the_form(reach, driver, monkeypatch):
    async def pems():
        return "cert", "key"

    monkeypatch.setattr(driver, "_credentials", pems)
    monkeypatch.setattr(probe, "needs_owner_key", lambda host: True)
    monkeypatch.setattr(probe, "owner_identity", lambda host: IDENTITY)
    reach(Appliance(handshake=lambda *_: TimeoutError("x")))
    answer = asyncio.run(_add(driver))["result"]
    assert answer["owner_key_required"] is True
    assert answer["identity"] == IDENTITY
    assert IDENTITY not in "".join(driver.logged)


def test_repair_checks_saves_and_then_says_only_that_there_is_a_key(
        reach, driver, modules):
    reach(Appliance())
    device = _paired(modules)

    async def run():
        view = View()
        await driver.on_repair(view, device)
        before = await view.handlers["repair_state"]({})
        outcome = await view.key()
        return before, outcome, await view.handlers["repair_state"]({})

    before, outcome, after = asyncio.run(run())
    assert outcome == {"running": False, "result": {"host": HOST, "port": 51900}}
    assert (before["owner_key"], after["owner_key"]) == (False, True)
    assert SECRET not in json.dumps(after) and IDENTITY not in json.dumps(after)
    assert SECRET not in "".join(driver.logged + device.logged)


def test_repair_reaches_an_appliance_with_a_key_by_its_key(reach, driver, modules):
    appliance = reach(Appliance())
    device = _paired(modules, KEY.to_store())
    result = asyncio.run(driver._on_repair_host(device, {"host": "192.0.2.88"}))
    assert result["ok"] is True and device.store["host"] == "192.0.2.88"
    assert "cert_pem" not in appliance.built[0][1]
    assert asyncio.run(driver._on_repair_test(device))["ok"] is True


def test_a_second_action_is_refused_while_one_runs(reach, driver, modules):
    """Ignored instead, the view would report the first one's outcome as the second's:
    a key saved that was never tried."""
    reach(Appliance())

    async def run():
        view = View()
        device = _paired(modules, KEY.to_store())
        await driver.on_repair(view, device)
        first = await view.handlers["repair_test"]({})
        with pytest.raises(ValueError, match="still running"):
            await view.key(key="cd" * 16)
        return await view.collect(first), device.store["owner_key"]

    state, stored = asyncio.run(run())
    assert state["result"]["ok"] is True and stored == SECRET


def test_the_identity_is_suggested_only_when_there_is_one(monkeypatch):
    for reported, expected in ((IDENTITY, IDENTITY), (None, ""), ("junk", ""),
                               ("00000000-0000-0000-0000-000000000000", "")):
        monkeypatch.setattr(probe, "_read_doxm", lambda host, r=reported: {"devowneruuid": r})
        assert probe.owner_identity(HOST) == expected


def test_a_report_hides_an_owner_key_wherever_it_turns_up():
    shown = json.dumps(support.redact({"/x/0": {**KEY.to_store(), "owneruuid": IDENTITY}}))
    assert SECRET not in shown and IDENTITY not in shown


@pytest.mark.parametrize("view", ["pair/configure.html", "repair/reconnect.html"])
def test_the_views_hide_the_key_and_say_how_it_is_kept(view):
    text = (ROOT / "drivers/appliance" / view).read_text()
    assert '<input type="password" id="key-key" autocomplete="off"' in text
    assert "without encryption" in text and "암호화되지 않은 채로" in text
    assert "clearKeyForm();" in text
    assert "getElementById('key-key').value = ''" in text
