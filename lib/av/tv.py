"""A paired TV, and its driver.

What makes it different from a soundbar is being off. Then it does not answer at all,
except that every few minutes it wakes for some seconds to say so. Neither is a fault, so
both show as off. All of this was measured by the reference (docs/samsung-tv.md) and none
of it here.
"""

import asyncio
import contextlib
import time

from lib import discovery, i18n
from lib.av import wol
from lib.av.device import ANSWER_S, SETTLE_S, AvDevice
from lib.av.driver import AvDriver
from lib.const import STORE_KNOWN_APPS, STORE_WAKE_MACS
from lib.registry import tv
from lib.registry.av import path
from lib.session import Answered, Session, WriteRefused

# How long a connection may take. One that worked took up to 3.5 s on a TV coming on.
HANDSHAKE_S = 5.0
# How long a turn-on is followed. TVs answered after 4 to 18 s. The last question is
# asked before this is up, and can take HANDSHAKE_S and ANSWER_S: 33 s in all. Only when
# something else there answers a handshake and then goes silent is it up to 8 s more.
WAKE_S = 25.0
LOOK_AGAIN_S = 2.0
# When a new port is looked for. Not at once, as a TV that is still dark makes that slow.
# With a question to a dead port in between this is twice, at about 7 and 18 s.
PORT_CHECK_AFTER_S = 6.0
PORT_CHECK_UNTIL_S = 21.0
PORT_CHECK_S = 4.0

CHANNEL, APP = "localthings_tv_channel", "localthings_tv_app"


class Explained(RuntimeError):
    """Already in words for the user."""


class TvDevice(AvDevice):
    _on: bool | None = None
    _off_until = 0.0        # a TV goes on answering "on" while it switches off
    _silences = 0
    _silence: Exception | None = None
    _arp_host: str | None = None

    async def on_init(self) -> None:
        self._power = asyncio.Lock()
        await super().on_init()

    def _make_session(self, cert_pem, key_pem, port: int | None = None) -> Session:
        session = super()._make_session(cert_pem, key_pem, port)
        session.handshake_timeout = HANDSHAKE_S
        return session

    def _say(self, key: str, **values) -> Explained:
        return Explained(i18n.translate(key, self._language, **values))

    def known_cause(self, exc: Exception) -> str | None:
        return str(exc) if isinstance(exc, Explained) else super().known_cause(exc)

    async def _apply(self, resources: dict, only_href: str | None = None) -> None:
        # A reading that was under way when the TV went off is from before.
        if self._on is not False:
            await super()._apply(resources, only_href)

    # --- on or off --------------------------------------------------------------

    async def _ask(self, tries: int = 2) -> bool | None:
        """Whether the TV says it is on, or None if it does not answer.

        Raises for an answer that is neither: a refused key or connection, a TV whose
        SmartThings service is off while the set itself may be showing a picture, or one
        that leaves the state out.
        """
        for _attempt in range(tries):
            try:
                rep = await self._session.read_resource(path(tv.SWITCH), first_wait=ANSWER_S)
            except Answered as exc:
                raise self._say("error.tv_service_offline") from exc
            except Exception as exc:
                if self.known_cause(exc):
                    raise
                self._silence = exc
                continue
            on = rep.get("value")
            if not isinstance(on, bool):
                raise self._say("error.tv_unclear")
            self._resources[tv.SWITCH] = rep
            return on
        return None

    async def _read_and_apply(self) -> None:
        on = await self._ask(tries=1 if self._on is False else 2)
        if on is None and await self._follow_moved_port():
            on = await self._ask(tries=1)
        if on is None:
            # Once may be a lost reply. And a TV this app cannot switch on again is not
            # shown as off: that would promise a switch that does nothing.
            self._silences += 1
            if (self._silences < 2 and self._on is not False) or not self._macs():
                raise self._silence or TimeoutError("the TV does not answer")
            await self._show_off()
            return
        self._silences = 0
        if not on:
            await self._show_off()
            return
        if time.monotonic() < self._off_until:
            return
        await self._show_on()
        await super()._read_and_apply()
        await self._remember()

    async def _show_on(self) -> None:
        self._on, self._off_until, self._silences = True, 0.0, 0
        if "onoff" in self.get_capabilities():
            await self.set_capability_value("onoff", True)
        await self.set_available()

    async def _show_off(self) -> None:
        self._on = False
        shown = self.get_capabilities()
        for capability, value in (("onoff", False), (CHANNEL, ""), (APP, "")):
            if capability in shown and self.get_capability_value(capability) != value:
                await self.set_capability_value(capability, value)
        await self.set_available()

    # --- what a TV that is on tells -----------------------------------------------

    def _macs(self) -> list:
        stored = (self.get_store() or {}).get(STORE_WAKE_MACS)
        return [address for address in (stored if isinstance(stored, list) else ())
                if wol.mac(address)]

    def _apps(self) -> dict:
        stored = (self.get_store() or {}).get(STORE_KNOWN_APPS)
        return dict(stored) if isinstance(stored, dict) else {}

    async def _remember(self) -> None:
        """Keep what is needed while the TV is off: where to send the packet that
        switches it on, and which apps there are. It names an app only while it runs."""
        try:
            info = self._resources.get(tv.DEVICE_INFO) or {}
            found = [wol.mac(info.get(tv.PREFIX + field)) for field in ("ethmac", "wifimac")]
            if self._arp_host != self._host:
                # A wired TV can report only its Wi-Fi address. This is the one in use.
                with contextlib.suppress(Exception):
                    found.append(wol.mac(await self.homey.arp.get_mac(self._host)))
                    self._arp_host = self._host
            before = self._macs()
            macs = [m for m in dict.fromkeys([*found, *before]) if m][:4]
            if set(macs) != set(before):
                await self.set_store_value(STORE_WAKE_MACS, macs)
            running = tv.running_app(self._resources.get(tv.CONTENT) or {})
            apps = self._apps()
            if running and apps.get(running[0]) != running[1]:
                await self.set_store_value(STORE_KNOWN_APPS, {**apps, running[0]: running[1]})
        except Exception as exc:
            self.log(f"remembering what the TV reports failed: {exc}")

    # --- commands ---------------------------------------------------------------

    async def _write(self, capability: str, value) -> None:
        if capability != "onoff":
            await super()._write(capability, value)
            return
        async with self._in_words(self._label(capability), "on" if value else "off"), \
                self._power:
            await (self._turn_on() if value else self._turn_off())

    async def _write_unworded(self, capability: str, value) -> None:
        await self._must_be_on()
        await super()._write_unworded(capability, value)

    async def _must_be_on(self) -> None:
        async with self._power:         # a turn-on under way is waited for
            if self._on and self._registry is not None:
                return
            # While it switches off it still says "on".
            if time.monotonic() >= self._off_until and await self._ask(
                    tries=1 if self._on is False else 2):
                await self._read_and_apply()
            if self._on is not True:
                raise self._say("error.tv_off")

    async def _turn_off(self) -> None:
        """Off only on the TV's own word, or on its silence. Anything else it answers,
        such as that its service is off, can come from a TV showing a picture."""
        if self._on is False and not await self._ask(tries=1):
            await self._show_off()
            return
        try:
            response = await self._session.write(path(tv.SWITCH), {"value": False})
        except WriteRefused:
            raise
        except Exception:
            # Switched off by its remote since the last look, most likely.
            if await self._ask(tries=1) or not self._macs():
                raise
            response = {}
        if not Session.write_accepted(response):
            raise self._say("error.write_rejected", capability=self._label("onoff"), value="off")
        self._off_until = time.monotonic() + SETTLE_S
        await self._show_off()

    async def _turn_on(self) -> None:
        """Done once the TV says that it is on, and an error if it does not.

        A packet comes first for a TV known to be off, as asking a dark one takes 8 s.
        A TV awake in standby ignores the packet and takes a write to its switch. One
        still switching off ignores both, and is sent another packet once it has.
        """
        began, macs = time.monotonic(), self._macs()
        again_at = self._off_until if began < self._off_until else None
        sent = self._on is False and bool(macs)
        if sent:
            await self._send_packet(macs)
        on, trouble = await self._look()
        if on is None and not macs:
            raise trouble or self._say("error.tv_no_mac")
        if not on:
            self._on = False            # from here on only a reading can change that
            if not sent:
                await self._send_packet(macs)
        written = False
        while not on:
            if again_at is not None and time.monotonic() >= again_at:
                again_at = None
                await self._send_packet(macs)
            if on is False and not written:
                written = await self._switch_on_in_standby()
            elif on is None and written:
                written = False         # it went back to sleep
                await self._send_packet(macs)
            await asyncio.sleep(LOOK_AGAIN_S)
            if self._on:                # a poll saw it come on
                break
            if on is None and (
                    PORT_CHECK_AFTER_S < time.monotonic() - began < PORT_CHECK_UNTIL_S):
                # Ahead of the question: on a port that is gone that takes HANDSHAKE_S.
                await self._follow_moved_port(within=PORT_CHECK_S)
            on, trouble = await self._look()
            if not on and time.monotonic() - began > WAKE_S - LOOK_AGAIN_S:
                if trouble is not None:
                    self._on = None     # it answers, so it need not be off
                    raise trouble
                await self._show_off()
                raise self._say("error.tv_not_on_yet")
        await self._show_on()
        self._soon(self._catch_up())

    async def _look(self) -> tuple[bool | None, Exception | None]:
        """(what `_ask` says, what it raised). A TV that is starting can answer with an
        error, so that counts only if it is the last word."""
        try:
            on = await self._ask(tries=1)
        except Exception as exc:
            self.log(f"the TV answered with an error: {exc}")
            return None, exc
        return (None if on and time.monotonic() < self._off_until else on), None

    async def _switch_on_in_standby(self) -> bool:
        try:
            response = await self._session.write(
                path(tv.SWITCH), {"value": True}, first_wait=ANSWER_S, resend=False)
        except Exception as exc:
            self.log(f"switching on from standby failed: {exc}")
            return False
        return Session.write_accepted(response)

    async def _send_packet(self, macs: list) -> None:
        if not macs:
            return
        to = wol.targets(self._host, discovery.local_subnet()[0])
        sent = await asyncio.get_running_loop().run_in_executor(None, wol.send, macs, to)
        self.log(f"sent {sent} wake-up packets")

    async def _catch_up(self) -> None:
        """Everything else the TV shows, without making the turn-on wait for it."""
        try:
            await self._read_and_apply()
        except Exception as exc:
            self.log(f"reading the TV after it came on failed: {exc}")

    # --- Flow cards -------------------------------------------------------------

    def apps(self) -> list[str]:
        """Names to offer: the apps this TV has been seen running, then its own screens."""
        offered = {}
        for name in (*sorted(self._apps().values(), key=str.casefold),
                     *tv.native_screens(self._resources.get(tv.LAUNCH) or {})):
            offered.setdefault(name.casefold(), name)
        return list(offered.values())

    async def tune(self, number: str) -> None:
        number = str(number or "").strip()
        if not tv.CHANNEL_NUMBER.fullmatch(number):
            raise self._say("error.tv_channel_number", value=number)
        await self._send(tv.CHANNEL, {tv.PREFIX + "channelNumber": number}, CHANNEL, number)

    async def launch(self, app: str) -> None:
        app = str(app or "").strip()
        if not app:
            raise self._say("error.tv_app_name")
        await self._send(tv.LAUNCH, lambda: tv.launch_body(
            self._resources.get(tv.LAUNCH) or {}, self._apps(), app), APP, app)

    async def _send(self, href: str, body, capability: str, value: str) -> None:
        label = self._label(capability)
        async with self._in_words(label, value):
            await self._must_be_on()
            if href not in self._resources:
                raise self._say("error.av_not_now", capability=label)
            response = await self._session.write(
                path(href), body() if callable(body) else body)
            if not Session.write_accepted(response):
                raise self._say("error.write_rejected", capability=label, value=value)
        for shown in (tv.CONTENT, tv.CHANNEL, tv.INPUT):
            if shown in self._resources:
                self._reread_later(shown, time.monotonic() + SETTLE_S)


class TvDriver(AvDriver):
    def _flow_cards(self):
        yield from super()._flow_cards()
        yield ("action", "tune_tv_channel", self._on_tune)
        yield ("action", "launch_tv_app", self._on_launch)

    async def on_init(self) -> None:
        await super().on_init()
        self._offer(self.homey.flow.get_action_card, "launch_tv_app", self._on_apps, "app")

    async def _on_tune(self, card_arguments, **_) -> None:
        await card_arguments["device"].tune(card_arguments.get("channel"))

    async def _on_launch(self, card_arguments, **_) -> None:
        picked = card_arguments.get("app")
        await card_arguments["device"].launch(
            picked.get("name") if isinstance(picked, dict) else picked)

    @staticmethod
    async def _on_apps(query="", device=None, **_) -> list:
        """What is known, and whatever was typed: the TV finds other apps by name."""
        typed = str(query or "").strip()
        names = [name for name in (device.apps() if device else ())
                 if typed.casefold() in name.casefold()]
        if typed and typed.casefold() not in (name.casefold() for name in names):
            names.append(typed)
        return [{"name": name} for name in names]

    def _registry_for(self, result: dict, language: str):
        reg = super()._registry_for(result, language)
        if (result["resources"].get(tv.SWITCH) or {}).get("value") is False:
            # It answers for a few seconds only, and not for everything.
            raise ValueError(i18n.translate("error.tv_standby", language))
        return reg
