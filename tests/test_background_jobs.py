"""Anything that reaches an appliance outlasts `Homey.emit`, so no view waits on it.

`Homey.emit` rejects after 30 s. Adding an appliance by address used to be one call, and
an address with no easy answer took longer than that: the user saw "Timeout after
30000ms" and the cause the app found later went nowhere (#11, #16).
"""

import asyncio
import importlib
import re
import sys
import threading
import types
from pathlib import Path

import pytest

from lib import probe

ROOT = Path(__file__).parent.parent
VIEWS = [ROOT / "drivers/appliance" / name
         for name in ("pair/configure.html", "repair/reconnect.html")]
HOST = "192.0.2.10"
SERIAL = "0TESTSERIAL0001"
FOUND = {"port": 49154, "serial": SERIAL, "device_types": ("oic.d.refrigerator",),
         "resources": {"/information/vs/0": {"x.com.samsung.da.modelNum": "TP2X_REF_21K|0|0"},
                       "/doors/vs/0": {}}}


class View:
    """One open view: the handlers of one pairing or repair session."""

    def __init__(self):
        self.handlers = {}

    def set_handler(self, name, handler):
        self.handlers[name] = handler

    async def emit(self, name, **data):
        # Far under the 30 s a view gets, and far over what starting a task takes.
        return await asyncio.wait_for(self.handlers[name](data), 2)

    async def until(self, state, done=lambda state: not state["running"]):
        for _ in range(500):
            if done(state):
                return state
            await asyncio.sleep(0.01)
            state = await self.emit("job_status", attempt=state["attempt"])
        raise AssertionError(f"still {state}")


class Probe:
    """`probe.probe` that answers an address only once the test lets it."""

    def __init__(self):
        self.gates, self.outcome, self.calls, self.active, self.most = {}, {}, [], 0, 0
        self.patient = {}

    def hold(self, host):
        self.gates[host] = threading.Event()
        return self.gates[host]

    def __call__(self, host, *credentials, report=lambda **_: None, fragmented=False):
        self.calls.append(host)
        self.patient[host] = fragmented is None
        self.active += 1
        self.most = max(self.most, self.active)
        report(stage="connect", port=49154)
        try:
            if host in self.gates:
                assert self.gates[host].wait(5)
            outcome = self.outcome.get(host, FOUND)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        finally:
            self.active -= 1


@pytest.fixture
def appliances(monkeypatch):
    fake = Probe()
    monkeypatch.setattr(probe, "probe", fake)
    monkeypatch.setattr(probe, "owner_identity", lambda host: "")
    return fake


@pytest.fixture
def driver(monkeypatch):
    stub, base = types.ModuleType("homey"), types.ModuleType("homey.driver")
    base.Driver = type("Driver", (), {})
    stub.driver = base
    monkeypatch.setitem(sys.modules, "homey", stub)
    monkeypatch.setitem(sys.modules, "homey.driver", base)
    module = importlib.import_module("lib.appliance.driver")

    async def setting(_homey, _key):
        return "pem"

    async def english(*_):
        return "en"

    monkeypatch.setattr(module.compat, "setting_get", setting)
    monkeypatch.setattr(module.compat, "ui_language", english)
    monkeypatch.setattr(module.compat, "remember_ui_language", english)
    instance = object.__new__(module.ApplianceDriver)
    instance.homey = types.SimpleNamespace(manifest={"version": "0"})
    instance.log = lambda *_: None
    instance.get_devices = lambda: []
    return instance


async def _pairing(driver):
    view = View()
    await driver.on_pair(view)
    return view


def _failure(key, host=HOST):
    return probe.ProbeFailure(f"error.{key}", host=host)


# --- adding by address ------------------------------------------------------


def test_the_view_is_answered_at_once_and_told_what_is_happening(driver, appliances):
    gate = appliances.hold(HOST)

    async def run():
        view = await _pairing(driver)
        started = await view.emit("probe", host=HOST)
        assert started["running"] is True
        now = await view.until(started, lambda state: "stage" in state)
        assert (now["stage"], now["port"]) == ("connect", 49154)
        assert now["seconds"] >= 0
        gate.set()
        return await view.until(now)

    result = asyncio.run(run())["result"]
    assert result["recognised"] is True
    assert result["device"]["store"]["host"] == HOST


@pytest.mark.parametrize("key,words", [
    ("probe_no_response", "Nothing answered"),
    ("probe_no_dtls_server", "no local control port"),
    ("probe_legacy_bridge", "8888"),
    ("probe_handshake_timeout", "did not answer the connection request"),
    ("probe_handshake_refused", "still holding the previous one"),
    ("probe_certificate_refused", "client certificate"),
])
def test_the_cause_arrives_however_long_it_took(driver, appliances, key, words):
    appliances.outcome[HOST] = _failure(key)

    async def run():
        view = await _pairing(driver)
        return await view.until(await view.emit("probe", host=HOST))

    state = asyncio.run(run())
    assert words in state["error"] and "{host}" not in state["error"]


def test_an_owner_key_appliance_offers_the_form(driver, appliances):
    appliances.outcome[HOST] = _failure("probe_owner_key_required")

    async def run():
        view = await _pairing(driver)
        return await view.until(await view.emit("probe", host=HOST))

    assert asyncio.run(run())["result"]["owner_key_required"] is True


# --- attempts do not mix ----------------------------------------------------


def test_a_view_opened_again_knows_nothing_of_the_last_one(driver, appliances):
    other = "192.0.2.20"
    gate = appliances.hold(HOST)
    appliances.outcome[other] = _failure("probe_no_response", other)

    async def run():
        closed = await _pairing(driver)
        first = await closed.emit("probe", host=HOST)
        view = await _pairing(driver)
        assert await view.emit("job_status", attempt=first["attempt"]) == {"running": False}
        second = await view.emit("probe", host=other)
        gate.set()
        mine = await view.until(second)
        await closed.until(first)
        assert await view.emit("job_status", attempt=first["attempt"]) == {"running": False}
        return mine

    mine = asyncio.run(run())
    assert other in mine["error"] and HOST not in mine["error"]


def test_a_retry_is_refused_until_the_first_ends_and_then_gets_its_own_outcome(
        driver, appliances):
    other = "192.0.2.20"
    gate = appliances.hold(HOST)
    appliances.outcome[other] = _failure("probe_no_response", other)

    async def run():
        view = await _pairing(driver)
        first = await view.emit("probe", host=HOST)
        with pytest.raises(ValueError, match="still running"):
            await view.emit("probe", host=other)
        gate.set()
        while appliances.active or not appliances.calls:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        # The view gave up on the first one, so nobody collected it.
        second = await view.emit("probe", host=other)
        assert second["attempt"] != first["attempt"]
        assert await view.emit("job_status", attempt=first["attempt"]) == {"running": False}
        return await view.until(second)

    assert other in asyncio.run(run())["error"]


def test_two_attempts_at_one_address_take_turns(driver, appliances):
    """They would share the source port this app pins per appliance."""
    gate = appliances.hold(HOST)

    async def run():
        closed, view = await _pairing(driver), await _pairing(driver)
        first = await closed.emit("probe", host=HOST)
        await closed.until(first, lambda state: "stage" in state)
        second = await view.emit("probe", host=HOST)
        now = await view.until(second, lambda state: "stage" in state)
        assert now["stage"] == "waiting"
        gate.set()
        await closed.until(first)
        return await view.until(second)

    assert asyncio.run(run())["result"]["recognised"] is True
    assert appliances.most == 1 and appliances.calls == [HOST, HOST]


def test_an_address_somebody_typed_is_given_the_slower_way_too(driver, appliances):
    async def run():
        view = await _pairing(driver)
        await view.until(await view.emit("probe", host=HOST))
        await driver._identify("192.0.2.77", "cert", "key", "en")

    asyncio.run(run())
    assert appliances.patient == {HOST: True, "192.0.2.77": False}, "a search is not"


# --- repair -----------------------------------------------------------------


class Device:
    def __init__(self):
        self.store = {"host": HOST, "port": 49154, "serial": SERIAL}
        self.moved, self.gate, self.stepped_aside = None, None, False

    def get_store(self):
        return dict(self.store)

    def get_name(self):
        return "unit"

    async def check_now(self):
        await self.gate.wait()
        return {"port": 49154, "serial": SERIAL}

    def probe_call(self, *args, **keywords):
        return probe.probe(*args, **keywords)

    async def probe_here(self, host, cert, key, owner_key, report, **keywords):
        self.stepped_aside = True
        return await asyncio.to_thread(
            probe.probe, host, cert, key, report=report, **keywords)

    def known_cause(self, _exc):
        return "refused"

    async def adopt_access(self, _result):
        pass

    async def move_to(self, host, port):
        self.moved = (host, port)


@pytest.mark.parametrize("name", ["repair_test", "repair_find", "repair_host"])
def test_repair_does_not_wait_either(driver, appliances, monkeypatch, name):
    """With the certificate too: a search takes a minute or two."""
    quiet = "192.0.2.5"
    appliances.outcome[quiet] = _failure("probe_handshake_timeout")
    gate = appliances.hold(HOST)

    async def sweep(**_):
        return [(quiet, 49154), (HOST, 49154)]

    monkeypatch.setattr("lib.discovery.sweep", sweep)

    async def run():
        device, view = Device(), View()
        device.gate = asyncio.Event()
        await driver.on_repair(view, device)
        state = await view.emit(name, host=HOST)
        assert state["running"] is True
        if name == "repair_find":
            state = await view.until(state, lambda now: now.get("index") == 2)
            assert (state["stage"], state["host"], state["total"]) == ("checking", HOST, 2)
        gate.set()
        device.gate.set()
        return await view.until(state), device

    state, device = asyncio.run(run())
    assert state["result"]["ok"] is True
    assert device.stepped_aside is (name != "repair_test"), "its own session is in the way"
    assert device.moved == (None if name == "repair_test" else (HOST, 49154))


def _opened(driver, device):
    async def open_view():
        view = View()
        await driver.on_repair(view, device)
        return view
    return open_view()


def test_a_closed_views_repair_does_not_undo_a_later_one(driver, appliances):
    """It may belong to an appliance whose serial cannot tell it from another."""
    right = "192.0.2.77"
    gate = appliances.hold(HOST)

    async def run():
        device = Device()
        device.store["serial"] = f"{HOST}:49154"
        closed = await _opened(driver, device)
        first = await closed.emit("repair_host", host=HOST)
        await closed.until(first, lambda state: "stage" in state)
        view = await _opened(driver, device)
        done = await view.until(await view.emit("repair_host", host=right))
        assert done["result"]["ok"] is True
        gate.set()
        return await closed.until(first), device

    late, device = asyncio.run(run())
    assert "later repair" in late["error"]
    assert device.moved == (right, 49154)


def test_a_key_entered_in_repair_takes_its_turn_too(driver, appliances):
    gate = appliances.hold(HOST)

    async def run():
        device = Device()

        async def use_owner_key(_key, host, report, confirm):
            assert appliances.active == 0, "two connections to one appliance at once"
            report(stage="read")
            confirm()
            return {"port": 49154}

        device.use_owner_key = use_owner_key
        closed = await _opened(driver, device)
        first = await closed.emit("repair_host", host=HOST)
        await closed.until(first, lambda state: "stage" in state)
        view = await _opened(driver, device)
        second = await view.emit("owner_key_start", host=HOST, key="ab" * 16,
                                 identity="11111111-2222-4333-8444-555555555555")
        await view.until(second, lambda state: state.get("stage") == "waiting")
        gate.set()
        await closed.until(first)
        return await view.until(second), device

    state, device = asyncio.run(run())
    assert state["result"] == {"host": HOST, "port": 49154}
    assert device.moved is None


@pytest.mark.parametrize("name, host, patient", [
    ("repair_host", HOST, True), ("repair_host", "192.0.2.5", True),
    ("repair_find", HOST, False)])
def test_only_a_typed_address_finds_out_again_how_to_connect(
        driver, appliances, monkeypatch, name, host, patient):
    async def sweep(**_):
        return [(host, 49154)]

    monkeypatch.setattr("lib.discovery.sweep", sweep)

    async def run():
        device, view = Device(), View()
        await driver.on_repair(view, device)
        return await view.until(await view.emit(name, host=host))

    assert asyncio.run(run())["result"]["ok"] is True
    assert appliances.patient == {host: patient}


@pytest.mark.parametrize("own, shown", [("10.0.0.2", "10.0.0"), ("", "")])
def test_a_guessed_subnet_is_not_shown_as_the_homeys(driver, monkeypatch, own, shown):
    monkeypatch.setattr("lib.discovery.local_subnet", lambda: ("10.0.0", own))
    assert asyncio.run(driver._on_get_state())["subnet"] == shown


def test_repair_says_why_when_the_appliance_did(driver, appliances, monkeypatch):
    appliances.outcome[HOST] = _failure("probe_owner_key_required")

    async def sweep(**_):
        return [(HOST, 49154)]

    monkeypatch.setattr("lib.discovery.sweep", sweep)

    async def run():
        device = Device()

        async def refuse():
            raise ConnectionError("x")

        device.check_now = refuse
        view = await _opened(driver, device)
        answers = [await view.until(await view.emit(name))
                   for name in ("repair_find", "repair_test")]
        device.known_cause = lambda _exc: None
        return [*answers, await view.until(await view.emit("repair_test"))]

    find, known, unknown = (state["result"] for state in asyncio.run(run()))
    assert find["reason"] == "probe_failed" and "owner key" in find["detail"]
    assert (known["reason"], known["detail"]) == ("probe_failed", "refused")
    assert unknown["reason"] == "unreachable"


# --- the views --------------------------------------------------------------


@pytest.mark.parametrize("path", VIEWS, ids=lambda path: path.stem)
def test_every_stage_has_words_and_every_job_is_collected_by_number(path):
    text = path.read_text()
    source = "".join((ROOT / "lib" / name).read_text() for name in (
        "probe.py", "appliance/driver.py", "av/search.py"))
    stages = set(re.findall(r'stage="(\w+)"', source))
    assert {"ports", "connect", "read", "cause", "waiting", "checking",
            "search", "fragmented"} == stages
    if path.parent.name == "pair":
        stages.discard("checking")      # only a repair searches through this job
    table = text.split("var OWNER_KEY_ONLY")[0]     # which only rewords some of them
    for stage in stages:
        assert len(re.findall(rf"^ +stage_{stage}:", table, re.M)) == 2, stage
    assert text.count("'job_status'") == 1
    assert "H.emit('job_status', { attempt: attempt })" in text
