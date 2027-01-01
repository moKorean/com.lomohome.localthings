"""Asyncio wrapper around DtlsCoapSession.

The library is thread-based: a reader thread owns the UDP socket and callers
block on a per-token Event. Homey's app runtime is asyncio, so every blocking
call goes through a worker thread, and one lock per session serialises access
because the library's rate limiter and pending-token table assume a single
logical caller.
"""

import asyncio
import contextlib

import cbor2
from smartthings_local.protocol.dtls_session import DtlsCoapSession

from . import per_href
from .const import (
    DTLS_LOCAL_PORT_BASES,
    FRAGMENTED_GET_TIMEOUT_S,
    PER_HREF_FULL_EVERY,
    PROBE_GET_TIMEOUT_S,
)
from .owner_key import OwnerKey, session_credentials
from .per_href import BATCH_QUERY, READ_BATCH_QUERY, READ_PER_HREF
from .probe import local_source_port, peer_holds_stale_session
from .resources import INFORMATION_HREF, parse_device0


class Answered(ConnectionError):
    """A reply that is not the resource: the session is alive."""


class WriteRefused(ConnectionError):
    """The appliance answered a write with something other than success."""


class Session:
    """One sustained DTLS-CoAP session to one appliance."""

    def __init__(self, host: str, port: int, cert_pem: str, key_pem: str, log=print,
                 on_notification=None, owner_key: OwnerKey | None = None,
                 read_mode: str | None = None, ephemeral_port: bool = False,
                 fragmented: bool = False, also: tuple = ()):
        self._host = host
        self._port = port
        self._cert_pem = cert_pem
        self._key_pem = key_pem
        self._owner_key = owner_key
        self._read_mode = read_mode
        self._ephemeral_port = ephemeral_port
        self._fragmented = fragmented
        # Read besides what the appliance lists. The first says which one it is.
        self._also = tuple(also)
        # How long a handshake may take. None leaves it to the library.
        self.handshake_timeout: float | None = None
        # Reading one resource at a time: what has been read, which of it matters to a
        # capability, and what changed while a round was under way.
        self._known: dict = {}
        # Listed by the appliance and not heard from yet.
        self._missing: set = set()
        self._round = asyncio.Lock()
        self._rounds = 0
        self._touched: set = set()
        self.interest: set | None = None
        # Set when another Session has taken this one's place. A read still under way
        # would otherwise reconnect, and hold the source port the new one needs.
        self.retired = False
        self._log = log
        self._session = None
        self._lock = asyncio.Lock()
        # on_notification(href, rep) is invoked on the event loop, never on the
        # library's reader thread.
        self._on_notification = on_notification
        self._loop = None
        self._subscribed: set = set()
        # Registered on a session that is gone, and not yet on the one that replaced it.
        self._to_resubscribe: set = set()
        self._resubscribing = None

    @property
    def connected(self) -> bool:
        return self._session is not None

    async def _run(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

    async def connect(self) -> None:
        async with self._lock:
            await self._connect_unlocked()

    def _dispatch(self, href: str, payload: bytes) -> None:
        """OBSERVE callback. Runs on the library's reader thread, so the decoded
        update is handed to the event loop rather than acted on here."""
        loop, callback = self._loop, self._on_notification
        if loop is None or callback is None:
            return
        try:
            rep = cbor2.loads(payload) if payload else None
        except Exception:
            return
        if isinstance(rep, dict):
            self._touched.add(href)
            loop.call_soon_threadsafe(callback, href, rep)

    async def _connect_unlocked(self) -> None:
        if self._session is not None:
            return
        if self.retired:
            raise ConnectionError("this session has been replaced")

        self._loop = asyncio.get_running_loop()

        def build(local_port: int):
            session = DtlsCoapSession(
                self._host,
                self._port,
                **session_credentials(
                    self._cert_pem, self._key_pem, self._owner_key, self._fragmented),
                local_port=local_port,
                on_notification=self._dispatch,
            )
            if self.handshake_timeout is None:
                session.connect()
            else:
                session.connect(timeout=self.handshake_timeout)
            session.start_reader()
            return session

        # Attempt 0 is the stable source port. A peer that rejects the handshake
        # because it is still holding the previous association gets one more try
        # per remaining port window; every other failure propagates immediately,
        # because retrying a bad certificate or an unreachable host on a new port
        # only turns one clear error into three slow ones.
        #
        # An appliance found to ignore the fixed port gets whatever the system picks.
        ports = [None] if self._ephemeral_port else [
            local_source_port(self._host, attempt)
            for attempt in range(len(DTLS_LOCAL_PORT_BASES))]
        last_attempt = len(ports) - 1
        refusal = None
        for attempt, local_port in enumerate(ports):
            try:
                self._session = await self._open(build, local_port)
                break
            except Exception as exc:
                refused = peer_holds_stale_session(exc)
                if attempt == last_attempt or not refused:
                    # The refusal says more than silence on the ports tried after it.
                    # Not "from exc": its own cause is what it is recognised by.
                    if refusal is not None and not refused:
                        raise refusal  # noqa: B904
                    raise
                refusal = refusal or exc
                self._log(
                    f"handshake rejected from :{local_port} ({exc}); the appliance "
                    f"is still holding the previous session — retrying from a new "
                    f"source port"
                )

        self._log(f"DTLS session established to {self._host}:{self._port}")

        # A fresh session carries no observations, so anything previously
        # subscribed must be re-registered or it goes silently stale. Not before
        # returning: the library sends five requests a second, so the 29 of an air
        # conditioner held back the command that had found the session dead for 6 s.
        self._to_resubscribe |= self._subscribed
        self._subscribed.clear()
        if self._to_resubscribe:
            self._resubscribing = asyncio.create_task(self._resubscribe(self._session))

    async def _open(self, build, local_port):
        """`build` in a worker thread, closing what it returns if nobody waits any more.

        Cancelling does not stop the thread. Its session would otherwise stay open with
        no owner when a device is removed while it connects. Closed in the background:
        the caller has been told to stop, and a handshake can take a while to end.
        """
        opening = asyncio.ensure_future(self._run(build, local_port))
        try:
            # Not shield(), which reports a handshake that fails later as a loop error.
            await asyncio.wait({opening})
        except asyncio.CancelledError:
            opening.add_done_callback(self._close_unclaimed)
            raise
        return opening.result()

    def _close_unclaimed(self, opening) -> None:
        if opening.cancelled() or opening.exception() is not None:
            return
        self._log("closing a session that opened after it was no longer wanted")
        asyncio.get_running_loop().run_in_executor(None, opening.result().close)

    async def _resubscribe(self, session) -> None:
        """Register everything again on `session`, letting other requests in between."""
        for path in sorted(self._to_resubscribe):
            async with self._lock:
                if self._session is not session:
                    return  # the next connection registers what is left
                if path not in self._to_resubscribe:
                    continue
                try:
                    await self._subscribe_unlocked(list(path))
                except Exception as exc:
                    self._log(f"re-subscribe /{'/'.join(path)} failed: {exc}")

    async def close(self) -> None:
        async with self._lock:
            await self._close_unlocked()

    async def _close_unlocked(self, dead: bool = False) -> None:
        """Close the session. `dead` is one that a request has just failed on.

        The library first takes back every observation, five a second: 6 s for an air
        conditioner, spent on a session that had stopped answering while the command
        that found out waited. So a dead one is told only that it is over. The observers
        it leaves cannot be mistaken for new ones, whose tokens are random.
        """
        session, self._session = self._session, None
        if session is None:
            return
        if dead and (forget := getattr(session, "_clear_observe_relations", None)):
            forget()
        # close_notify matters: without it the appliance keeps an orphaned
        # association for 5-15 minutes and the next session's reads hang.
        try:
            await self._run(session.close)
        except Exception as exc:
            self._log(f"session close failed: {exc}")

    async def subscribe(self, path_segs: list[str]) -> None:
        """Register an OBSERVE. The initial notification and every later change
        arrive through the on_notification callback."""
        async with self._lock:
            await self._connect_unlocked()
            await self._subscribe_unlocked(path_segs)

    async def _subscribe_unlocked(self, path_segs: list[str]) -> None:
        session = self._session
        await self._run(lambda: session.subscribe(list(path_segs)))
        self._subscribed.add(tuple(path_segs))
        self._to_resubscribe.discard(tuple(path_segs))

    @property
    def subscription_count(self) -> int:
        return len(self._subscribed | self._to_resubscribe)

    async def read_device0(self) -> dict:
        """Full {href: rep} snapshot. Reconnects once on a dropped session."""
        if self._read_mode == READ_PER_HREF:
            return await self._read_per_href()
        query = BATCH_QUERY if self._read_mode == READ_BATCH_QUERY else ()
        payload = await self._get(["device", "0"], query)
        return parse_device0(cbor2.loads(payload))

    @property
    def missing(self) -> frozenset:
        """Resources the appliance lists and the last snapshot had to leave out."""
        return frozenset(self._missing)

    async def _read_per_href(self) -> dict:
        """One round at a time: two would clear each other's record of what changed."""
        async with self._round:
            return await self._read_round()

    async def _read_round(self) -> dict:
        """The same snapshot, one resource at a time.

        The identity resource goes first and has to answer: it is how the device knows
        it is still talking to its own appliance, and a dead session shows up there
        instead of as a round of timeouts. The lock is taken per resource, so a command
        never waits for a whole round. Whatever was written or reported during the round
        is read again at the end, or an older reading would overwrite it.
        """
        if not self._known:
            async with self._lock:
                await self._connect_unlocked()
                try:
                    self._known, self._missing = await self._run(
                        per_href.read_every, self._session, self._also)
                except (ConnectionError, TimeoutError):
                    await self._close_unlocked(dead=True)
                    raise
                if not self._known:
                    await self._close_unlocked(dead=True)
                    raise ConnectionError("too few of the listed resources answered")
            return dict(self._known)

        first = next((href for href in (INFORMATION_HREF, *self._also)
                      if href in self._known), min(self._known))
        self._known[first] = await self.read_resource(per_href.segments(first))
        self._rounds += 1
        wanted = self._known.keys() - per_href.UNREAD
        full = self.interest is None or not self._rounds % PER_HREF_FULL_EVERY
        if not full:
            wanted &= self.interest
        self._touched.clear()
        await self._refresh(sorted(wanted - {first}))
        await self._refresh(sorted(self._touched & set(self._known)))
        # Soon after the start, then only now and then: some are listed and never answer.
        if full or self._rounds <= 3:
            for href in sorted(self._missing):
                await self._refresh([href])
        return dict(self._known)

    async def _refresh(self, hrefs: list[str]) -> None:
        silent = 0
        for href in hrefs:
            async with self._lock:
                await self._connect_unlocked()
                try:
                    rep = await self._run(per_href.read_one, self._session, href)
                except per_href.ONE_RESOURCE_ONLY as exc:
                    # Several unanswered in a row is the appliance and not the resource.
                    silent += isinstance(exc, TimeoutError)
                    if silent < 3:
                        continue
                    await self._close_unlocked(dead=True)
                    raise
                except ConnectionError:
                    await self._close_unlocked(dead=True)
                    raise
            silent = 0
            self._missing.discard(href)
            if rep is not None:
                self._known[href] = rep

    @contextlib.asynccontextmanager
    async def closed(self):
        """This session closed and kept closed, for as long as the block takes."""
        async with self._lock:
            await self._close_unlocked()
            yield

    async def while_closed(self, fn, *args):
        """Run blocking `fn` with this session closed and kept closed.

        For a probe of the same appliance, which needs the source port this session is
        pinned to. A poll that comes due meanwhile waits for it.
        """
        async with self.closed():
            return await self._run(fn, *args)

    async def read_resource(self, path_segs: list[str],
                            first_wait: float | None = None) -> dict:
        """One resource's own representation, off the batch path.

        `/device/0` is a Collection and does not carry everything the appliance
        hosts — `/oic/d`, the one place OCF standardises "what am I", is absent
        from every batch response. Answering whether real hardware populates it
        needs a direct GET, so this is the read-only counterpart to `write`.

        With `first_wait` it is asked once, for that long. A session that does not
        answer is closed, so the write this reading was for starts on a new one.
        """
        if first_wait is None:
            payload = await self._get(list(path_segs))
        else:
            async with self._lock:
                await self._connect_unlocked()
                try:
                    payload = await self._get_unlocked(path_segs, timeout=first_wait)
                except Answered:
                    raise
                except (ConnectionError, TimeoutError):
                    await self._close_unlocked(dead=True)
                    raise
        decoded = cbor2.loads(payload)
        return decoded if isinstance(decoded, dict) else {"value": decoded}

    async def _get(self, path_segs: list[str], query=()) -> bytes:
        async with self._lock:
            await self._connect_unlocked()
            try:
                return await self._get_unlocked(path_segs, query)
            except (ConnectionError, TimeoutError) as exc:
                self._log(f"GET /{'/'.join(path_segs)} failed ({exc}); reconnecting")
                await self._close_unlocked(dead=not isinstance(exc, Answered))
                await self._connect_unlocked()
                return await self._get_unlocked(path_segs, query)

    async def _get_unlocked(self, path_segs: list[str], query=(),
                            timeout=None) -> bytes:
        session = self._session
        if timeout is None:
            timeout = FRAGMENTED_GET_TIMEOUT_S if self._fragmented else PROBE_GET_TIMEOUT_S

        def do_get():
            if query:
                return session.get(path_segs, query=query, timeout=timeout)
            return session.get(path_segs, timeout=timeout)

        code, payload = await self._run(do_get)
        if code != 0x45 or not payload:
            raise Answered(
                f"GET /{'/'.join(path_segs)} -> {code >> 5}.{code & 0x1F:02d}"
            )
        return payload

    async def write(self, path_segs: list[str], body: dict,
                    first_wait: float = PROBE_GET_TIMEOUT_S,
                    resend: bool = True) -> dict:
        """POST a resource update and return the device's parsed response.

        The device echoes the new value plus a `controlResponse.result` flag; a
        2.04 code alone is not proof the write was accepted, so callers should
        check the flag.

        Reconnects and retries once when the *send* fails, the way `_get` already
        does. Reads recovered from a session Samsung's firmware had closed between
        polls and writes did not, so a command issued into a stale session was lost
        with nothing but an error to show for it — the asymmetry, not the firmware,
        was the bug.

        Only a transport failure is retried. A reply carrying a non-success code is
        the appliance answering on a live session, and re-sending it just asks a
        second time for something already refused — the induction cooktop answers
        4.05 to every write it will never accept.

        `first_wait` is how long the session at hand gets before it is taken for dead.
        Without `resend` a lost reply is an error, for a command such as "next track"
        that would be carried out twice.
        """
        encoded = cbor2.dumps(body)
        self._touched.add("/" + "/".join(path_segs))

        def post_with(session, timeout):
            return session.post(path_segs, encoded, timeout=timeout)

        async with self._lock:
            await self._connect_unlocked()
            session = self._session
            try:
                code, payload = await self._run(post_with, session, first_wait)
            except (ConnectionError, TimeoutError) as exc:
                self._log(f"POST /{'/'.join(path_segs)} failed ({exc}); reconnecting")
                await self._close_unlocked(dead=True)
                if not resend:
                    raise
                await self._connect_unlocked()
                code, payload = await self._run(
                    post_with, self._session, PROBE_GET_TIMEOUT_S)

        if code not in (0x44, 0x45):  # 2.04 Changed / 2.05 Content
            raise WriteRefused(
                f"POST /{'/'.join(path_segs)} -> {code >> 5}.{code & 0x1F:02d}"
            )
        if not payload:
            return {}
        try:
            return cbor2.loads(payload)
        except Exception:
            return {}

    @staticmethod
    def write_accepted(response: dict) -> bool:
        """Whether the device's own ack says the write took.

        Absent flag counts as accepted — not every resource returns one, and the
        CoAP code already succeeded by this point.
        """
        control = (response or {}).get("controlResponse")
        if not isinstance(control, dict) or "result" not in control:
            return True
        return bool(control["result"])
