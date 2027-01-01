"""An appliance whose address changed is found again without restarting the app (#21).

The search by serial number ran once, on the third failed poll, and never again until the
app was restarted. An appliance that was off or not yet back on the network at that moment
stayed unavailable at its old address. Two that moved together were also searched for
together, from the same source port, and could each spoil the other's only attempt.

The devices here run their real poll loop, on a clock that jumps to the next thing due.
"""

import asyncio
import contextlib
import heapq
import itertools
import types

import pytest

from lib import discovery, probe
from tests.test_advertised_port import device_module, driver_module  # noqa: F401

INFO = "/information/vs/0"
OVEN, MICROWAVE, FRIDGE = "SERIAL-OVEN", "SERIAL-MICROWAVE", "SERIAL-FRIDGE"
MINUTE, HOUR = 60.0, 3600.0
A, B, C, D = (f"192.0.2.{n}" for n in (10, 11, 20, 21))
ELSEWHERE = "198.51.100.7"
_sleep = asyncio.sleep


class Clock:
    """Virtual time: whoever sleeps is woken when nothing else is left to do."""

    def __init__(self):
        self.now, self._waiting, self._order = 1000.0, [], itertools.count()

    async def sleep(self, seconds, *_):
        woken = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiting, (self.now + seconds, next(self._order), woken))
        await woken

    async def run(self, seconds):
        until = self.now + seconds
        while True:
            for _ in range(40):
                await _sleep(0)
            if not self._waiting or self._waiting[0][0] > until:
                self.now = until
                return
            self.now, _, woken = heapq.heappop(self._waiting)
            if not woken.done():
                woken.set_result(None)


class Network:
    """Which appliance answers where, and what reaching for it does."""

    def __init__(self, clock, **at):
        self.clock, self.at, self.devices = clock, {}, []
        self.sweeps = []            # when each began
        self.probes = []            # (when, host)
        self.hidden = set()         # from the sweep only
        self._newest = {}           # host: the last to open a socket for it

    async def read(self, host):
        if host not in self.at:
            await self.clock.sleep(12)
            raise TimeoutError("no answer")
        return {INFO: {"x.com.samsung.da.serialNum": self.at[host]}}

    async def sweep(self, subnet=None, **_):
        base = subnet or "192.0.2"
        self.sweeps.append((self.clock.now, base))
        await self.clock.sleep(15)
        return [(h, 49154) for h in sorted(self.at.keys() - self.hidden)
                if h.rpartition(".")[0] == base]

    async def probe(self, host, *_args, **_keywords):
        """Two at one address share its source port: the newer socket gets the answers."""
        self.probes.append((self.clock.now, host))
        mine = self._newest[host] = object()
        await self.clock.sleep(5)
        if self._newest[host] is not mine or host not in self.at:
            raise TimeoutError("no answer")
        return {"port": 49155, "serial": self.at[host]}

    def probed(self, host):
        return sum(1 for _, each in self.probes if each == host)


@pytest.fixture
def home(device_module, monkeypatch):  # noqa: F811
    clock = Clock()
    network = Network(clock)

    async def setting(*_):
        return "pem"

    monkeypatch.setattr(device_module.compat, "setting_get", setting)
    monkeypatch.setattr(device_module, "time", types.SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)
    monkeypatch.setattr(discovery, "local_subnet", lambda *_: ("192.0.2", "192.0.2.1"))
    monkeypatch.setattr(discovery, "sweep", network.sweep)
    monkeypatch.setattr(probe, "probe", network.probe)

    class Paired(device_module.ApplianceDevice):
        def __init__(self, serial, host):
            self.store = {"host": host, "port": 49154, "serial": serial}
            self._host, self._port, self._serial = host, 49154, serial
            self._language, self._failures = "en", 0
            self._observing = self._observe_pending = False
            self._registry, self.available, self.logged = object(), True, []
            self.homey = types.SimpleNamespace(
                drivers=types.SimpleNamespace(get_driver=self._driver))
            self._session = self._make_session()
            network.devices.append(self)

        @staticmethod
        def _driver(name):
            if name != "appliance":
                raise KeyError(name)
            return types.SimpleNamespace(get_devices=lambda: list(network.devices))

        def _make_session(self, *_):
            host = self._host

            async def close():
                pass

            return types.SimpleNamespace(
                close=close, read_device0=lambda: network.read(host), retired=False)

        def get_store(self):
            return dict(self.store)

        async def set_store_value(self, key, value):
            self.store[key] = value

        async def set_available(self):
            self.available = True

        async def set_unavailable(self, reason):
            self.available = reason

        def get_settings(self):
            return {}

        def log(self, *args):
            self.logged.append(" ".join(map(str, args)))

        def at(self):
            return self._host, self.store["host"], self.available

        async def _nothing(self, *_, **__):
            pass

        _sync_capabilities = _sync_capability_options = _apply = _nothing
        _try_observe = _sync_settings = _nothing

        def _evaluate_observe(self):
            pass

    def scenario(steps):
        """`steps(loop-bound helpers)` with every blocking call run on the clock."""
        async def run():
            def in_executor(_executor, fn, *args):
                async def call():
                    result = fn(*args)
                    return await result if asyncio.iscoroutine(result) else result
                return asyncio.ensure_future(call())

            asyncio.get_running_loop().run_in_executor = in_executor
            loops = []

            def start(device):
                loops.append(asyncio.create_task(device._poll_loop()))
                return device

            try:
                await steps(start)
            finally:
                for loop in loops:
                    loop.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await loop

        asyncio.run(run())

    return types.SimpleNamespace(
        clock=clock, network=network, device=Paired, run=scenario)


def test_one_that_comes_back_late_at_a_new_address_is_found_without_a_restart(home):
    """The report: nothing was there yet when the one search ran."""
    home.network.at = {A: OVEN}

    async def steps(start):
        oven = start(home.device(OVEN, A))
        await home.clock.run(MINUTE)
        home.network.at = {}
        await home.clock.run(20 * MINUTE)
        assert len(home.network.sweeps) >= 1 and oven.available is not True
        home.network.at = {B: OVEN}
        await home.clock.run(70 * MINUTE)
        assert oven.at() == (B, B, True)
        assert oven.store["port"] == 49155

    home.run(steps)


def test_two_that_move_together_are_both_found(home):
    """As reported, an oven and a microwave. Each answers to one prober at a time."""
    home.network.at = {A: OVEN, C: MICROWAVE}

    async def steps(start):
        oven, microwave = start(home.device(OVEN, A)), start(home.device(MICROWAVE, C))
        await home.clock.run(MINUTE)
        home.network.at = {B: OVEN, D: MICROWAVE}
        await home.clock.run(15 * MINUTE)
        assert oven.at() == (B, B, True)
        assert microwave.at() == (D, D, True)

    home.run(steps)


@pytest.mark.parametrize("every", [30, 300])
def test_two_that_swapped_addresses_each_follow_their_own(home, every):
    """One on push is polled every 300 s. Until then it does not know that its address is
    another's now, and its last good poll must not keep the other from looking there."""
    home.network.at = {A: OVEN, C: MICROWAVE}

    async def steps(start):
        oven, microwave = home.device(OVEN, A), home.device(MICROWAVE, C)
        microwave._poll_interval = lambda: every
        start(oven), start(microwave)
        await home.clock.run(MINUTE)
        home.network.at = {A: MICROWAVE, C: OVEN}
        await home.clock.run(4 * MINUTE)
        assert oven.at() == (C, C, True), "at the first search"
        await home.clock.run(30 * MINUTE)
        assert oven.at() == (C, C, True)
        assert microwave.at() == (A, A, True)

    home.run(steps)


def test_an_address_taken_over_from_one_that_left_later_is_asked(home):
    """The fridge was still there after the oven was lost, and is not any more."""
    home.network.at = {A: OVEN, C: FRIDGE}

    async def steps(start):
        oven, fridge = start(home.device(OVEN, A)), start(home.device(FRIDGE, C))
        await home.clock.run(MINUTE)
        del home.network.at[A]
        await home.clock.run(1.5 * MINUTE)
        assert fridge._confirmed_at > oven._lost_at > 0 and not home.network.sweeps
        home.network.at = {C: OVEN, D: FRIDGE}
        await home.clock.run(2 * MINUTE)
        assert oven.at() == (C, C, True), "at the first search"
        await home.clock.run(10 * MINUTE)
        assert fridge.at() == (D, D, True)

    home.run(steps)


def test_an_address_is_asked_when_its_device_stopped_proving_itself(home):
    """A TV that went dark counts as polled, and its address can be given to another."""
    home.network.at = {A: OVEN, C: "SERIAL-TV"}

    async def steps(start):
        oven, tv = start(home.device(OVEN, A)), start(home.device("SERIAL-TV", C))
        await home.clock.run(MINUTE)
        del home.network.at[A]
        await home.clock.run(1.5 * MINUTE)
        assert tv._confirmed_at > oven._lost_at > 0

        async def dark():
            pass

        tv._read_and_apply = dark
        home.network.at = {C: OVEN}
        await home.clock.run(HOUR)
        assert tv._failures == 0 and oven.at() == (C, C, True)

    home.run(steps)


def test_a_whole_house_that_moved_does_not_wait_long(home):
    """A router that forgot its leases. They search one after the other."""
    old = [f"192.0.2.{n}" for n in range(30, 39)]
    new = [f"192.0.2.{n}" for n in range(50, 59)]
    serials = [f"SERIAL-{n}" for n in range(9)]
    home.network.at = dict(zip(old, serials, strict=True))

    async def steps(start):
        devices = [start(home.device(s, h)) for h, s in home.network.at.items()]
        await home.clock.run(MINUTE)
        home.network.at = dict(zip(new, serials, strict=True))
        await home.clock.run(15 * MINUTE)
        assert [d.at() for d in devices] == [(h, h, True) for h in new]

    home.run(steps)


def test_one_that_is_off_is_searched_for_ever_more_rarely(home):
    """And what answers to its own serial meanwhile is left alone: a probe takes the
    source port of its live session."""
    home.network.at = {A: OVEN, C: FRIDGE}

    async def steps(start):
        oven, fridge = start(home.device(OVEN, A)), start(home.device(FRIDGE, C))
        await home.clock.run(MINUTE)
        del home.network.at[A]
        await home.clock.run(HOUR)
        assert 2 <= len(home.network.sweeps) <= 5
        await home.clock.run(23 * HOUR)
        began = [when for when, _ in home.network.sweeps]
        assert 20 <= len(began) <= 28, "rarely, and not ever more rarely without end"
        assert min(b - a for a, b in itertools.pairwise(began)) >= 5 * MINUTE
        assert home.network.probed(C) <= 1
        assert oven.at()[:2] == (A, A) and fridge.at() == (C, C, True)

        # Switched on again where it was: nothing to find, and the next loss is new.
        home.network.at[A] = OVEN
        await home.clock.run(10 * MINUTE)
        assert oven.at() == (A, A, True)
        before = len(home.network.sweeps)
        home.network.at = {B: OVEN, C: FRIDGE}
        await home.clock.run(10 * MINUTE)
        assert oven.at() == (B, B, True)
        assert len(home.network.sweeps) == before + 1

    home.run(steps)


def test_one_on_another_subnet_is_searched_for_there_again(home):
    home.network.at = {ELSEWHERE: OVEN}

    async def steps(start):
        oven = start(home.device(OVEN, ELSEWHERE))
        await home.clock.run(MINUTE)
        home.network.at = {}
        await home.clock.run(20 * MINUTE)
        home.network.at = {"198.51.100.9": OVEN}
        await home.clock.run(70 * MINUTE)
        assert oven.at() == ("198.51.100.9", "198.51.100.9", True)
        assert {base for _, base in home.network.sweeps} == {"198.51.100", "192.0.2"}

    home.run(steps)


@pytest.mark.parametrize("taken", [True, False])
def test_an_appliance_with_another_serial_is_never_taken(home, taken):
    """Not even one of the same model, wherever it is."""
    home.network.at = {A: OVEN}

    async def steps(start):
        oven = start(home.device(OVEN, A))
        await home.clock.run(MINUTE)
        home.network.at = {A: "ITS-TWIN"} if taken else {B: "ITS-TWIN"}
        await home.clock.run(6 * HOUR)
        assert oven.at()[:2] == (A, A) and oven.available is not True
        assert len(home.network.sweeps) > 2

    home.run(steps)


def test_one_without_a_usable_serial_is_not_searched_for(home):
    async def steps(start):
        start(home.device(f"{A}:49154", A))
        await home.clock.run(6 * HOUR)
        assert home.network.sweeps == []

    home.run(steps)


def test_a_search_under_way_does_not_undo_a_repair(home):
    """Repair may re-point the device while the network is being asked."""
    home.network.at = {}

    async def steps(start):
        oven = start(home.device(OVEN, A))
        while not home.network.sweeps:
            await home.clock.run(5)
        home.network.at = {B: OVEN, C: FRIDGE}
        await oven.move_to(B, 49160)
        await home.clock.run(2 * MINUTE)
        assert oven.at() == (B, B, True) and oven.store["port"] == 49160
        assert home.network.probes == []

    home.run(steps)


@pytest.mark.parametrize("during", ["the last of the sweep", "a probe"])
def test_a_repair_during_the_rest_of_a_search_counts_as_found(home, during):
    home.network.at = {D: OVEN} if during == "a probe" else {}

    async def steps(start):
        oven = start(home.device(OVEN, A))
        while not (home.network.probes if during == "a probe" else home.network.sweeps):
            await home.clock.run(1)
        home.network.at[B] = OVEN
        if during != "a probe":
            # What the sweep returns was decided before the appliance was there.
            home.network.hidden = {B}
        await oven.move_to(B, 49160)
        assert oven._confirmed_at == 0
        await home.clock.run(30)
        assert oven.at() == (B, B, True) and oven.store["port"] == 49160
        assert oven._confirmed_at > 0, "read at once, not at the end of the back-off"

    home.run(steps)


@pytest.mark.parametrize("repaired", [True, False])
def test_a_new_port_is_asked_for_in_turn(home, monkeypatch, repaired):
    """And not at all if Repair moved the device while it waited."""
    home.network.at = {A: OVEN, B: OVEN}
    monkeypatch.setattr(probe, "advertised_ports", lambda host: [49155])

    async def steps(_start):
        oven = home.device(OVEN, A)
        async with discovery.turn(A):
            looking = asyncio.create_task(oven._follow_moved_port())
            await home.clock.run(MINUTE)
            assert home.network.probes == []
            if repaired:
                await oven.move_to(B, 49160)
        await home.clock.run(MINUTE)
        assert await looking is True
        assert home.network.probed(A) == (not repaired) and home.network.probed(B) == 0
        assert (oven.store["host"], oven.store["port"]) == (
            (B, 49160) if repaired else (A, 49155))

    home.run(steps)


def test_a_search_waits_for_a_view_that_is_connecting(home, driver_module):  # noqa: F811
    """A view adding the appliance at an address holds that address' source port."""
    home.network.at = {A: OVEN}

    async def steps(start):
        oven = start(home.device(OVEN, A))
        await home.clock.run(MINUTE)
        home.network.at = {B: OVEN}
        async with object.__new__(driver_module.ApplianceDriver)._turn(B):
            await home.clock.run(5 * MINUTE)
            assert len(home.network.sweeps) == 1 and home.network.probed(B) == 0
        await home.clock.run(MINUTE)
        assert oven.at() == (B, B, True)

    home.run(steps)
