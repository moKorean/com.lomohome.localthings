"""A paired soundbar or TV.

An appliance in most ways: the same session, polling, Repair and owner key. What differs
follows the reference, which has measured these boards:

- They are never subscribed to. A subscription cuts the SmartThings app off from the
  device until it is unplugged.
- There is no serial number. The OCF device id in `/oic/d` takes its place.
- Settings come and go with the input, the sound mode and standby. A capability stays
  once it was added, or every evening would take the Flows that use it along.
"""

import asyncio
import contextlib
import functools
import threading
import time

from lib import i18n, probe
from lib.appliance.device import ApplianceDevice
from lib.av import search
from lib.per_href import READ_PER_HREF
from lib.registry.av import NOTHING, path
from lib.resources import OIC_D, OIC_P
from lib.session import Answered, Session, WriteRefused

# How long a write may take to show (reference `write_settle_s`).
SETTLE_S = 6.0
# How long one question may take that only asks whether the device is there.
ANSWER_S = 3.0
# How long a connection may take while something waits for it. One that worked took up to
# 3.5 s, on a TV coming on.
HANDSHAKE_S = 5.0
# A search for a lost port is sent thousands of datagrams, so each that finds nothing
# doubles the wait for the next. After a power cycle the network is back before the
# service is, and that has this long to come up (reference `port_search.py`).
SEARCH_AGAIN_S = 300.0
BOOT_S = 300.0


class AvDevice(ApplianceDevice):
    _NOT_KEPT = "error.av_not_kept"
    _searches = 0
    _search_after = 0.0
    _gone_since: float | None = None
    _searching: asyncio.Task | None = None
    _wrong: frozenset = frozenset()     # ports that were tried and were not it

    async def on_init(self) -> None:
        self._stop_search = threading.Event()
        self._moving = asyncio.Lock()
        await super().on_init()

    async def on_uninit(self) -> None:
        self._stop_search.set()
        await super().on_uninit()

    def _make_session(self, cert_pem, key_pem, port: int | None = None) -> Session:
        # `/device/0` has neither of the two, and none of these boards serves it.
        session = Session(
            self._host, port or self._port, cert_pem, key_pem, log=self.log,
            owner_key=self._owner_key, read_mode=READ_PER_HREF,
            ephemeral_port=self._ephemeral_port, also=(OIC_D, OIC_P))
        session.retired = self._stop_search.is_set()    # removed: it opens nothing more
        return session

    async def _try_observe(self) -> None:
        """Never. See above."""

    # --- finding it again -----------------------------------------------------

    async def use_owner_key(self, owner_key, host, report=lambda **_: None,
                            confirm=lambda: None) -> dict:
        return await search.and_again(functools.partial(
            super().use_owner_key, owner_key, host, report, confirm),
            host, report, self._stop_search)

    async def _read_and_apply(self) -> None:
        await super()._read_and_apply()
        # It answered. A poll that shows a dark TV as off does not get here.
        self._searches, self._search_after, self._gone_since = 0, 0.0, None

    async def _follow_moved_port(self, within: float | None = None) -> bool:
        """Re-point at the port the device listens on now, if that one takes its key.

        The appliances' way asks only for an advertised port, which these do not have,
        and probes everything, which a turn-on cannot wait for. `within` is for a caller
        in a hurry. Anyone else may start a search of every port, which goes on by itself.
        """
        host, port = self._host, self._port
        until = None if within is None else time.monotonic() + within
        try:
            async with asyncio.timeout(within):
                moved = await asyncio.get_running_loop().run_in_executor(
                    None, search.moved, host, port, within is not None)
        except TimeoutError:
            return False
        if not moved:
            self._not_ours = None       # whoever it was has gone
            if within is None and await self._search_is_due():
                self._searching = self._soon(self._search())
            return False
        return await self._try_ports(host, port, moved, until)

    async def move_to(self, host: str, port: int) -> None:
        """Also for Repair, which has to have the last word: it waits for a port that is
        being tried, and whoever finds one after it does not use it."""
        async with self._moving:
            self._not_ours, self._wrong = None, frozenset()
            await super().move_to(host, port)

    async def _try_ports(self, host: str, before: int, ports: list[int],
                         until: float | None = None) -> bool:
        """Move to the one of `ports` that takes the key and is this device, if any.

        Each is asked over a connection of its own. The device keeps the port it has, in
        the store too, until another one has proved right. None but the first is begun
        after `until`, so the next time starts with those that were left out.
        """
        async with self._moving:
            if (host, before) != (self._host, self._port):
                return True             # moved meanwhile, by Repair or a search
            credentials = await self._probe_args()
            if credentials is None or (host, ports) == self._not_ours:
                return False
            right, refused = None, 0
            # The source port is the same, so the two cannot be open at once.
            async with self._session.closed():
                for index, port in enumerate(sorted(ports, key=self._wrong.__contains__)):
                    if index and until is not None and time.monotonic() > until:
                        break
                    try:
                        # Not cancelled with the poll when the device is removed: a
                        # handshake goes on in its thread, and has to be closed after.
                        who = await asyncio.shield(
                            self._who_is_at(self._make_session(*credentials[:2], port=port)))
                        if search.same_id(who.get("di"), self._serial):
                            right = port
                            break
                        refused += 1
                    except Exception as exc:
                        refused += probe.refuses_owner_key(exc)
                        self.log(f"{host}:{port} did not answer: {exc}")
                    self._wrong |= {port}
            if right is not None:
                self._wrong = frozenset()
                await super().move_to(host, right)
                self.log(f"{host} now answers on {right} instead of {before}")
                return True
            if refused == len(ports):   # one that was silent may just be starting up
                self._not_ours = (host, ports)
            return False

    @staticmethod
    async def _who_is_at(trial: Session) -> dict:
        trial.handshake_timeout = HANDSHAKE_S
        try:
            return await trial.read_resource(path(OIC_D), first_wait=ANSWER_S)
        finally:
            await trial.close()

    async def _search_is_due(self) -> bool:
        """Whether something is at the address, the port is closed there, and the last
        search was a while ago.

        A device that is dark, or silent on a port it still has, is not searched. One in
        standby whose network still answers is, and so is another machine that was given
        the address. Neither is taken for this device.
        """
        now = time.monotonic()
        if now < self._search_after:
            return False
        if not await asyncio.to_thread(search.refuses, self._host, self._port):
            self._gone_since = None
            return False
        self._gone_since = self._gone_since or now
        booted = (now - self._gone_since >= BOOT_S
                  or not await asyncio.to_thread(search.refuses, self._host, search.STACK_PORT))
        # Last, as another caller can have begun one during these questions.
        return booted and now >= self._search_after and (
            self._searching is None or self._searching.done())

    async def _search(self) -> None:
        """Ask every port, and read the device again if one turns out to be it."""
        host, current = self._host, self._port
        self.log(f"{host} is on and {current} is closed; asking every port")
        try:
            try:
                found = await asyncio.to_thread(
                    search.find, host, self._serial, self._stop_search)
            finally:
                # Only an answer clears this. A port that refuses the key is no result.
                self._search_after = time.monotonic() + SEARCH_AGAIN_S * 2 ** self._searches
                self._searches += 1
            ports = [port for port in found if port != current]
            if ports and await self._try_ports(host, current, ports):
                await self._read_and_apply()
        except Exception as exc:
            self.log(f"searching {host} failed: {exc}")

    def _soon(self, work) -> asyncio.Task:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _undecided(self) -> set:
        return {spec.capability for spec in self._registry.specs}

    def _observable_hrefs(self) -> list:
        """What every round reads, which here is all this list is for."""
        own = set(self.get_capabilities())
        return sorted({
            href for spec in self._registry.specs if spec.capability in own
            for href in (spec.href, *spec.also_moves) if href in self._resources})

    async def _apply_href(self, href: str) -> None:
        # Several readings here depend on more than their own resource.
        if self._registry is None:
            return
        try:
            await self._sync_capability_options()
            await self._apply(self._resources)
        except Exception as exc:
            self.log(f"applying {href} failed: {exc}")

    async def set_capability_value(self, capability: str, value) -> None:
        """A value the picker does not have must not cost the whole poll."""
        try:
            await super().set_capability_value(capability, value)
        except Exception as exc:
            spec = self._registry.spec_for(capability) if self._registry else None
            if spec is None or spec.options is None:
                raise
            self.log(f"Homey did not take {capability}={value!r}: {exc}")

    # --- choices ------------------------------------------------------------

    def choices(self, capability: str) -> list:
        """(id, name) of what can be chosen now, for a Flow card to offer."""
        if self._registry is None:
            return []
        spec = self._registry.spec_for(capability, self._resources)
        if spec is None or spec.options is None:
            return []
        rep = self._resources.get(spec.href) or {}
        found = []
        for row in spec.options(rep, self._resources).get("values", ()):
            try:
                spec.write(row["id"], rep)
            except Exception:
                continue    # held by the device without being on offer
            title = row["title"]
            found.append((row["id"], title.get(self._language) or title["en"]))
        return found

    def _label_value(self, capability: str, value) -> str:
        return dict(self.choices(capability)).get(
            value, "-" if value == NOTHING else super()._label_value(capability, value))

    def _label(self, capability: str) -> str:
        try:
            title = self.homey.manifest["capabilities"][capability]["title"]
            return title.get(self._language) or title["en"]
        except Exception:
            # One of Homey's own, which the app has no title of.
            label = i18n.translate(key := f"av_label.{capability}", self._language)
            return super()._label(capability) if label == key else label

    # --- writes ---------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _in_words(self, label: str, value):
        """Whatever goes wrong inside, as a sentence. The appliances' code raises its own
        as RuntimeError; anything else is the library's."""
        async with self._moving:        # a port being tried may be the one to send it to
            pass
        try:
            yield
        except RuntimeError:
            raise
        except Exception as exc:
            self.log(f"{label} = {value!r} failed: {exc}")
            text = self.known_cause(exc) or (
                i18n.translate("error.write_rejected", self._language,
                               capability=label, value=value)
                if isinstance(exc, WriteRefused) else
                i18n.translate("error.av_no_answer", self._language, host=str(self._host)))
            raise RuntimeError(text) from exc

    async def _write(self, capability: str, value) -> None:
        async with self._in_words(self._label(capability),
                                  self._label_value(capability, value)):
            await self._write_unworded(capability, value)

    async def _write_unworded(self, capability: str, value) -> None:
        spec = (self._registry.spec_for(capability, self._resources)
                if self._registry else None)
        if spec is not None and spec.ready and not spec.ready(self._resources):
            # Something may have started to play since the last poll.
            for href in (spec.href, *spec.also_moves):
                if href in self._resources:
                    with contextlib.suppress(Answered):
                        self._resources[href] = await self._session.read_resource(path(href))
        if spec is not None and spec.writable and not (
                spec.applies(self._resources)
                and (spec.ready is None or spec.ready(self._resources))):
            raise RuntimeError(i18n.translate(
                "error.av_not_now", self._language, capability=self._label(capability)))
        if spec is not None and spec.relative:
            await self._command(spec, value)
            return
        await super()._write(capability, value)
        if spec is not None and not spec.confirm:
            # Show what the device made of it, rather than what was asked.
            self._read_back(spec)

    async def _command(self, spec, value) -> None:
        path_segs, body = spec.write(value, self._resources.get(spec.href) or {})
        self.log(f"{spec.capability} -> /{'/'.join(path_segs)} {body}")
        response = await self._session.write(path_segs, body, resend=False)
        if not Session.write_accepted(response):
            raise RuntimeError(i18n.translate(
                "error.write_rejected", self._language,
                capability=self._label(spec.capability), value=value))
        self._read_back(spec)

    def _read_back(self, spec) -> None:
        for href in (spec.href, *spec.also_moves):
            if href in self._resources:
                self._reread_later(href, time.monotonic() + SETTLE_S)
