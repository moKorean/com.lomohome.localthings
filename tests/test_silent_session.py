"""A command given to a session the appliance has stopped answering on.

Measured 2027-01-01: an air conditioner switched itself on, left the off that followed
unanswered, and refused the new session made to send it again. The off failed after
17.4 s. Two things the library update had changed were behind most of that, and no test
saw either, because every one of them stood in for the library.
"""

import asyncio
import socket
import threading
import time

import cbor2
import pytest
from smartthings_local.errors import SessionError, SessionTimeoutError
from smartthings_local.protocol.dtls_session import DtlsCoapSession

from lib import session as session_module
from lib.cert import mint_self_signed
from lib.const import DTLS_LOCAL_PORT_BASES, URGENT_WAIT_S
from lib.probe import peer_holds_stale_session
from lib.registry import airconditioner
from lib.session import Session
from tests.test_ac_power_after_mode import _AirConditioner, _quiet, build  # noqa: F401

POWER = ["power", "vs", "0"]


@pytest.fixture
def refusing_peer():
    """Answers every ClientHello with one fatal alert, and notes where it came from."""
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer.settimeout(5)
    seen = []

    def serve(alert):
        def run():
            try:
                while True:
                    _hello, source = peer.recvfrom(4096)
                    seen.append(source[1])
                    peer.sendto(bytes([21, 0xFE, 0xFD, *[0] * 8, 0, 2, 2, alert]), source)
            except OSError:
                pass
        threading.Thread(target=run, daemon=True).start()
        return peer.getsockname()[1], seen

    yield serve
    peer.close()


@pytest.mark.parametrize("alert", [50, 10, 20, 47, 40])
def test_the_real_library_refused_on_one_port_is_tried_from_the_others(
        refusing_peer, alert):
    port, seen = refusing_peer(alert)
    cert, key = mint_self_signed("12345678-1234-1234-1234-123456789abc")
    session = Session("127.0.0.1", port, cert, key, log=lambda *_: None)
    with pytest.raises(ConnectionError):
        asyncio.run(session.connect())
    assert sorted(set(seen)) == [base + 1 for base in DTLS_LOCAL_PORT_BASES]


class _Appliance:
    """Makes the sessions, in the order of `script`, and keeps one record of them."""

    def __init__(self, *script):
        self.script, self.events, self.waited, self.silent = list(script), [], 0.0, False

    def __call__(self, _host, _port, *, local_port, **_kwargs):
        return _Dtls(self, self.script.pop(0), local_port)


class _Dtls:
    def __init__(self, appliance, kind, local_port):
        self.appliance, self.kind, self.local_port = appliance, kind, local_port

    def connect(self):
        self.appliance.events.append(("connect", self.local_port))
        if self.kind == "refuses":
            raise SessionError() from ConnectionError("DTLS backend failed")
        if self.kind == "unreachable":
            raise SessionTimeoutError()

    def start_reader(self):
        pass

    def close(self):
        self.appliance.events.append("close")

    def _answer(self, event, timeout):
        self.appliance.events.append(event)
        if self.kind == "silent" and self.appliance.silent:
            self.appliance.waited += timeout
            raise SessionTimeoutError()

    def subscribe(self, path):
        self.appliance.events.append(("subscribe", *path))

    def post(self, _path, _payload, timeout):
        self._answer("post", timeout)
        return 0x44, b""

    def get(self, _path, timeout):
        self._answer("get", timeout)
        return 0x45, cbor2.dumps({"x.com.samsung.da.power": "On"})


@pytest.fixture
def connected(monkeypatch):
    def make(*script, subscriptions=29):
        appliance = _Appliance("silent", *script)
        monkeypatch.setattr(session_module, "DtlsCoapSession", appliance)
        session = Session("10.0.0.1", 5683, "cert", "key", log=lambda *_: None)

        async def start():
            for number in range(subscriptions):
                await session.subscribe([f"{number:02}"])
            appliance.events.clear()
            appliance.silent = True
        return appliance, session, start
    return make


async def _registered(session):
    await session._resubscribing


def test_a_command_goes_out_before_anything_is_subscribed_again(connected):
    appliance, session, start = connected("answers")

    async def run():
        await start()
        await session.write(POWER, {"x": 1})
        assert appliance.events == ["post", "close", ("connect", 49701), "post"]
        assert session.subscription_count == 29
        await _registered(session)

    asyncio.run(run())
    assert [e for e in appliance.events if e[0] == "subscribe"] == [
        ("subscribe", f"{number:02}") for number in range(29)]
    assert session.subscription_count == 29


def test_a_command_waits_for_one_subscription_and_not_for_all(connected):
    appliance, session, start = connected("answers")

    async def run():
        await start()
        await session.write(POWER, {"x": 1})
        appliance.events.clear()
        async with asyncio.timeout(2):
            while not appliance.events:
                await asyncio.sleep(0)
        await session.write(POWER, {"x": 2})
        assert len(appliance.events) < 5, appliance.events
        await _registered(session)

    asyncio.run(run())
    assert len(session._subscribed) == 29


def test_what_was_not_registered_yet_is_registered_on_the_next_session(connected):
    _, session, start = connected("answers", "answers")

    async def run():
        await start()
        await session.write(POWER, {"x": 1})
        first = session._resubscribing
        await session.close()
        await first
        assert session.subscription_count == 29
        await session.connect()
        await _registered(session)

    asyncio.run(run())
    assert len(session._subscribed) == 29 and not session._to_resubscribe


def test_the_real_library_lets_go_of_a_silent_session_at_once(monkeypatch):
    """29 observations at five a second, once to take back and once to register.

    The library is the real one down to the datagram, so its pacing is in this.
    """
    sent, told = [], []

    class Dtls(DtlsCoapSession):
        silent = True

        def connect(self):
            self.conn, self.sock = object(), socket.socket()
            self.answers = not Dtls.silent
            Dtls.silent = False

        def start_reader(self):
            pass

        def _check_live(self):
            pass

        def _send_dgram(self, _datagram):
            self._last_send_ts = time.monotonic()
            sent.append(self)

        def _send_close_notify(self, *_):
            told.append(self)

        def post(self, *_args, **_kwargs):
            self.pace()
            if not self.answers:
                raise SessionTimeoutError()
            return 0x44, b""

    monkeypatch.setattr(session_module, "DtlsCoapSession", Dtls)
    cert, key = mint_self_signed("12345678-1234-1234-1234-123456789abc")
    session = Session("127.0.0.1", 5683, cert, key, log=lambda *_: None)

    async def run():
        await session.connect()
        old = session._session
        old._min_req_interval = 0.0
        for number in range(29):
            await session.subscribe([f"{number:02}"])
        old._min_req_interval = 0.2
        sent.clear()
        started = time.monotonic()
        await session.write(POWER, {"x": 1})
        assert time.monotonic() - started < 1.5
        assert old not in sent
        # Without it the appliance may refuse the next session for minutes.
        assert told == [old]
        session._resubscribing.cancel()

    asyncio.run(run())


def test_an_answer_that_is_an_error_does_not_cost_the_session(connected):
    appliance, session, start = connected()

    async def run():
        await start()
        session._session.get = lambda *_a, **_k: (0x84, b"")
        with pytest.raises(ConnectionError):
            await session.read_resource(POWER, first_wait=URGENT_WAIT_S)

    asyncio.run(run())
    assert session.connected and "close" not in appliance.events


def test_an_ordinary_read_takes_back_the_observations_of_a_live_session(connected):
    """It starts again after an error reply too, and this appliance is listening."""
    _, session, start = connected("answers")
    forgotten = []

    async def run():
        await start()
        session._session.get = lambda *_a, **_k: (0x84, b"")
        session._session._clear_observe_relations = lambda: forgotten.append(1)
        await session.read_resource(POWER)
        await session.write(POWER, {"x": 1})

    asyncio.run(run())
    assert forgotten == []


def test_a_refusal_is_reported_over_the_silence_after_it(connected):
    _, session, start = connected("refuses", "unreachable")

    async def run():
        await start()
        await session.close()
        with pytest.raises(SessionError) as caught:
            await session.connect()
        assert peer_holds_stale_session(caught.value)

    asyncio.run(run())


def test_reading_again_lets_an_off_go_first(build):  # noqa: F811
    """The re-read after a mode finds the session silent just as the user sends an off."""
    unit = _AirConditioner()
    device, order, lock, waits = build(unit), [], asyncio.Lock(), []
    read, write = unit.read_resource, unit.write

    async def reading(path, first_wait=None):
        async with lock:
            order.append("read")
            waits.append(first_wait)
            await asyncio.sleep(0.02)
            if len(waits) == 1:
                raise SessionTimeoutError()
            return await read(path)

    async def writing(path, body, **kwargs):
        async with lock:
            order.append("write")
            return await write(path, body, **kwargs)

    unit.read_resource, unit.write = reading, writing

    async def run():
        await device._write("localthings_ac_mode", "Fan")
        while not waits:
            await asyncio.sleep(0.001)
        await device._write("onoff", False)
        await _quiet(device)

    asyncio.run(run())
    assert order[:3] == ["write", "read", "write"] and len(waits) >= 2
    assert set(waits) == {URGENT_WAIT_S}
    assert unit.powered == "Off" and device.shown["onoff"] is False


@pytest.mark.parametrize("cached", ["On", "Off"], ids=["sent at once", "read first"])
def test_an_off_gets_through_a_silent_session_and_a_refused_one(
        connected, build, cached):  # noqa: F811
    """As it happened, with the handshake answered from another source port."""
    appliance, session, start = connected("refuses", "answers")
    device = build(_AirConditioner(power=cached))
    device._session = session

    async def run():
        await start()
        await device._write("onoff", False)
        await _registered(session)

    asyncio.run(run())
    first = "post" if cached == "On" else "get"
    assert appliance.events[:5] == [
        first, "close", ("connect", 49701), ("connect", 50001), "post"]
    assert appliance.waited == URGENT_WAIT_S
    assert device.shown["onoff"] is False


def test_an_off_answered_late_and_refused_the_second_time_is_a_success(build):  # noqa: F811
    """The first one did arrive, so the second asks for what the unit already holds."""
    unit = _AirConditioner(power="On")
    device = build(unit)

    async def late(path, body, first_wait):
        unit.resources["/power/vs/0"] = dict(body)
        return {"controlResponse": {"result": False}}

    unit.write = late
    asyncio.run(device._write("onoff", False))
    assert device._resources["/power/vs/0"] == unit.resources["/power/vs/0"]


def test_only_a_write_that_may_arrive_twice_is_hurried():
    assert [s.capability for s in airconditioner.REGISTRY.specs if s.urgent] == ["onoff"]
