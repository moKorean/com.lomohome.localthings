"""Removing a device while it connects must not leave the finished session behind.

Cancelling the task does not stop the worker thread. The handshake went on to succeed
with nobody left to receive it, so the session stayed open: its reader thread kept the
source port, and the appliance kept an association nobody would ever end.
"""

import asyncio
import threading

import pytest

from lib import session as session_module
from lib.session import Session


@pytest.fixture
def slow(monkeypatch):
    """Sessions whose handshake finishes only when the test lets it."""

    class Slow:
        release = threading.Event()
        started = threading.Event()
        closed = threading.Event()
        fails = False

        def __init__(self, *_args, **_kwargs):
            pass

        def connect(self):
            self.started.set()
            assert self.release.wait(5)
            if self.fails:
                raise ConnectionError("no answer")

        def start_reader(self):
            pass

        def close(self):
            self.closed.set()

    monkeypatch.setattr(session_module, "DtlsCoapSession", Slow)
    monkeypatch.setattr(session_module, "session_credentials", lambda *_: {})
    return Slow


async def _cancel_while_connecting(slow) -> Session:
    session = Session("192.0.2.7", 49154, "cert", "key", log=lambda *_: None)
    task = asyncio.create_task(session.connect())
    assert await asyncio.to_thread(slow.started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    return session


def test_a_session_that_opens_after_the_cancel_is_closed(slow):
    async def scenario():
        session = await _cancel_while_connecting(slow)
        session.retired = True
        await asyncio.wait_for(session.close(), 2)   # as on_uninit does, not held up
        slow.release.set()
        assert await asyncio.to_thread(slow.closed.wait, 2), "left open"
        assert not session.connected

    asyncio.run(scenario())


def test_a_handshake_that_fails_after_the_cancel_says_nothing(slow):
    slow.fails = True
    complaints = []

    async def scenario():
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, context: complaints.append(context))
        await _cancel_while_connecting(slow)
        slow.release.set()
        await asyncio.sleep(0.1)

    asyncio.run(scenario())
    assert not complaints
    assert not slow.closed.is_set()
