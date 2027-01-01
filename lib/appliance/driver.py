"""Pairing for Samsung appliances.

The client certificate is configured once in the app settings, so pairing only
needs an IP address. Before creating anything, the driver sweeps for the live DTLS
port and confirms the appliance answers /device/0 — a device that appears in Homey
has demonstrably been talked to.
"""

import asyncio
import contextlib
import functools
import itertools
import time
import weakref

from homey import driver

from lib import cert, compat, discovery, i18n, probe, registry, support
from lib.const import (
    DRIVERS,
    SETTING_LEAF_CERT,
    SETTING_LEAF_KEY,
    SETTING_PAIR_ENV,
    STORE_EPHEMERAL_PORT,
    STORE_FRAGMENTED,
    STORE_HOST,
    STORE_PORT,
    STORE_READ_MODE,
    STORE_SERIAL,
)
from lib.owner_key import InvalidOwnerKey, OwnerKey
from lib.registry import ac_mode_matrix
from lib.registry.base import NeverOffered
from lib.resources import read_identity

# _repair_target is synchronous and raises before the handler can await anything, so
# this one message is resolved in English. It only appears if the SDK gives neither a
# device on the session nor an id in the payload, which no observed version does.
_REPAIR_NO_DEVICE = i18n.translate("error.repair_no_device")

# Where an unsupported appliance gets reported. Kept next to the manifest's
# `bugs.url` rather than derived from it: the view shows it as text a user has to
# be able to read and retype, so it must not silently become undefined.
_ISSUE_URL = "https://github.com/moKorean/com.lomohome.localthings/issues/new"

# The capability the light Flow cards drive. Named once so the cards, the
# listeners and the registry cannot drift apart.
CAPABILITY_LIGHT = "localthings_display_light"


# How long an outcome can be asked for again after it was handed out.
_OUTCOME_KEPT_S = 60

# Numbers no two attempts share, whichever view they belong to.
_ATTEMPTS = itertools.count(1)


class _Job:
    """Work one view asked for, run in the background and collected by polling.

    `Homey.emit` gives up after 30 s and reaching an appliance can take longer: an
    unanswered handshake is 12 s by itself, and searching the network takes minutes. What
    the user then saw was "Timeout after 30000ms" in place of the cause (#11, #16).

    One job belongs to one session, so a view opened again starts with nothing. Within a
    session every attempt has a number and its outcome is handed out only for that number.
    It is dropped a minute after, because a pairing outcome can hold an owner key, and not
    at once, because the answer that carried it may have been lost on the way.
    """

    def __init__(self):
        self._task = None
        self._attempt = None
        self._started = 0.0
        self._progress = {}
        self._handed_out = False

    def report(self, **progress) -> None:
        """What the work is doing now. Called from the probe's thread too."""
        self._progress = progress

    def start(self, work, language: str) -> dict:
        """Run `work`, or refuse while something else runs.

        Refused and not ignored, or the view would take the other one's outcome for its
        own. The other is not cancelled, since that would not stop the probe's thread.
        """
        if self._task is not None and not self._task.done():
            work.close()
            raise ValueError(i18n.translate("error.still_working", language))
        self._attempt = next(_ATTEMPTS)
        self._started = time.monotonic()
        self._progress = {}
        self._handed_out = False
        self._task = asyncio.create_task(work)
        return self._running()

    def _running(self) -> dict:
        return {"running": True, "attempt": self._attempt,
                "seconds": int(time.monotonic() - self._started), **self._progress}

    def status(self, attempt) -> dict:
        if self._task is None or attempt != self._attempt:
            return {"running": False}
        if not self._task.done():
            return self._running()
        if not self._handed_out:
            self._handed_out = True
            asyncio.get_running_loop().call_later(
                _OUTCOME_KEPT_S, self._drop, self._attempt)
        return {"running": False, **self._task.result()}

    def _drop(self, attempt) -> None:
        if attempt == self._attempt:
            self._task = None

# {event loop: {host: lock}} of every driver here. See `ApplianceDriver._turn`.
_TURNS = weakref.WeakKeyDictionary()


class ApplianceDriver(driver.Driver):
    # Which of the registry's types this driver pairs.
    DRIVER_ID = "appliance"

    async def on_init(self) -> None:
        self.log("LocalThings appliance driver init")
        registered = 0
        for kind, card_id, listener in self._flow_cards():
            # Registered one at a time: a card that fails to resolve must not take
            # the others down with it, which a single try block around the lot does.
            try:
                getter = (self.homey.flow.get_condition_card if kind == "condition"
                          else self.homey.flow.get_action_card)
                getter(card_id).register_run_listener(listener)
                registered += 1
            except Exception as exc:
                self.log(f"registering {kind} card {card_id} failed: {exc}")
        self.log(f"registered {registered} flow card listeners")

    def _flow_cards(self):
        """(kind, card id, listener) for every card this driver backs.

        The per-capability cards are generated — 96 of them — so their listeners are
        generated here too, from the same manifest the cards came from. Writing one
        listener per card would be a hundred near-identical functions, and the first
        one to drift from its card would fail only for whoever owned that appliance.
        """
        yield ("condition", "is_pushing", self._on_is_pushing)
        yield ("condition", "light_is_on", self._on_light_is_on)
        yield ("action", "set_light", self._on_set_light)
        yield ("action", "set_ac_settings", self._on_set_ac_settings)

        for capability in self._custom_capabilities():
            stem = capability[len("localthings_"):]
            yield ("condition", f"{stem}_is", self._condition_for(capability))
            yield ("action", f"set_{stem}", self._action_for(capability))

    def _custom_capabilities(self) -> list:
        """Every capability this app defines, read from the running manifest.

        Taken from the manifest rather than from a list in the code: the cards were
        generated from the same source, so the two cannot disagree about what exists.
        Cards the generator chose not to emit simply fail to resolve, and the loop
        above logs that one and carries on.
        """
        try:
            declared = (self.homey.manifest or {}).get("capabilities") or {}
        except Exception as exc:
            self.log(f"reading capabilities from the manifest failed: {exc}")
            return []
        # The soundbar and TV drivers listen to their own.
        return [c for c in declared if c.startswith("localthings_")
                and not c.startswith(("localthings_soundbar_", "localthings_tv_"))]

    # Generic listeners. Each closes over one capability id, so a card knows which
    # value it reads or writes without the listener having to be written out.

    def _condition_for(self, capability: str):
        async def listener(card_arguments, **_) -> bool:
            args = card_arguments or {}
            device = args.get("device")
            if device is None:
                return False
            current = device.get_capability_value(capability)
            if current is None:
                return False
            # No `state` branch here, unlike _action_for. Not one of the generated
            # condition cards declares that argument: their titles use Homey's own
            # `!{{is|is not}}` inversion, so a boolean condition reports the value and
            # Homey negates it when the user picks the second form. Reading a `state`
            # argument would have been answering a question no card asks.
            wanted = args.get("value")
            if isinstance(current, bool):
                return bool(current)
            if isinstance(current, (int, float)) and not isinstance(current, bool):
                try:
                    # "at least", matching the card's own wording.
                    return float(current) >= float(wanted)
                except (TypeError, ValueError):
                    return False
            return str(current) == str(wanted)

        return listener

    def _action_for(self, capability: str):
        async def listener(card_arguments, **_) -> None:
            args = card_arguments or {}
            device = args.get("device")
            if device is None:
                raise ValueError(_REPAIR_NO_DEVICE)
            # `state` is the boolean cards' argument; everything else carries `value`.
            value = (str(args["state"]).lower() == "on" if "state" in args
                     else args.get("value"))
            # Through the capability listener, not set_capability_value: that would
            # move Homey's copy and never touch the appliance, and it would not raise
            # when the appliance refuses.
            await device.trigger_capability_listener(capability, value)

        return listener

    async def _on_is_pushing(self, card_arguments, **_) -> bool:
        device = (card_arguments or {}).get("device")
        return bool(device is not None and device.is_pushing())

    # The light is a custom capability, so Homey generates no Flow cards for it —
    # only system capabilities like `onoff` get those. Declared and wired here.

    async def _on_light_is_on(self, card_arguments, **_) -> bool:
        device = (card_arguments or {}).get("device")
        if device is None:
            return False
        return bool(device.get_capability_value(CAPABILITY_LIGHT))

    async def _on_set_light(self, card_arguments, **_) -> None:
        """Set the light, letting a refusal fail the Flow.

        set_capability_value alone would only move Homey's copy. Going through the
        capability listener is what actually writes to the appliance and raises when
        it rejects the change, so a Flow does not report a success it did not get.
        """
        args = card_arguments or {}
        device = args.get("device")
        if device is None:
            raise ValueError(_REPAIR_NO_DEVICE)
        wanted = str(args.get("state") or "").strip().lower() == "on"
        await device.trigger_capability_listener(CAPABILITY_LIGHT, wanted)

    # The order settings are applied in. Power first, because the rest of the
    # appliance's surface only means anything once it is on. Mode next, because it
    # decides whether the others are even accepted. Temperature after mode for the
    # same reason. Air purify and the comfort mode last: both are independent of
    # the rest and neither disturbs it.
    _AC_STEPS = (
        ("power", "onoff", lambda v: v == "on"),
        ("mode", "localthings_ac_mode", str),
        ("temperature", "target_temperature", float),
        ("fan", "localthings_fan_mode", str),
        ("direction", "localthings_wind_direction", str),
        ("air_purify", "localthings_air_purify", lambda v: v == "on"),
        ("convenient", "localthings_convenient_mode", str),
    )

    async def _on_set_ac_settings(self, card_arguments, **_) -> None:
        """Apply several air-conditioner settings in one card.

        Chaining the separate cards is what this replaces, and the reason it is
        needed is that they race with the appliance rather than with each other.
        Each card decides what to send from this app's cached copy of
        `/device/0`, which is refreshed by polling — up to five minutes apart once
        the device is on push. A card that runs right after another therefore acts
        on the state from *before* the previous one, and Samsung units change what
        they report as they go.

        One measured contributor: a write payload for a list-shaped resource sends
        only the entry id and the field being changed, and folding that into the
        cache used to replace the whole list — so straight after a setpoint write
        the cached entry had lost `current`, `minimum`, `maximum` and `increment`.
        That is fixed in `_fold_write_into`, but it is why a step deciding from the
        cache left by the previous one could misbehave.

        This card refreshes the appliance before it starts and again after every
        step, so each decides from what the appliance holds now, and applies them in
        an order the appliance accepts.
        """
        args = card_arguments or {}
        device = args.get("device")
        if device is None:
            raise ValueError(_REPAIR_NO_DEVICE)

        wanted = []
        for name, capability, convert in self._AC_STEPS:
            raw = args.get(name)
            if raw in (None, "", "keep"):
                continue
            if name == "temperature" and not float(raw):
                # There is no "unset" for a number argument — Homey always sends
                # one — so zero is the skip, which the argument title states.
                continue
            wanted.append((name, capability, convert(raw)))
        if not wanted:
            return

        # One refresh up front, so nothing below decides from a cache that may be
        # five minutes old — including the operating mode consulted next.
        await device.refresh_now()
        wanted = self._drop_what_the_mode_will_not_take(device, wanted)

        # A setting that already holds is not sent. Each step costs a write, a settle
        # wait and a re-read, so a Flow that re-asserts what the appliance is already
        # doing — the common case for "when I get home, cool to 24, fan 3, purify on"
        # — went through all of that to change nothing. Skipping is safe *here*
        # specifically because of the refreshes this card already does: the value
        # compared against was read from the appliance either by the refresh above or
        # by the previous step's own re-read, so it is at most a couple of seconds
        # old, not the five minutes a poll cache can be.
        #
        # It also cannot weaken what the card promises, because it only removes a
        # write and never a check: `wanted` keeps every requested setting, including
        # the skipped ones, so the reconcile pass below still verifies all of them.
        # That matters — applying one setting can knock another out of place, and a
        # setting skipped as already-correct can be exactly the one that drifts.
        applied = 0
        for _name, capability, value in wanted:
            if self._value_matches(device.get_capability_value(capability), value):
                self.log(f"{capability}={value!r} already set; not sending")
                continue
            await self._apply_step(device, capability, value)
            applied += 1

        if not applied:
            # Nothing was sent, so nothing can have drifted, and the state was
            # confirmed a moment ago by the comparisons above. The reconcile pass
            # would only re-read the appliance to reach the same answer.
            self.log("every requested setting already held; nothing sent")
            return

        # Applying settings in order is not enough on its own: a later one can undo
        # an earlier one. Reported on this hardware — with the operating mode
        # confirmed as AI Comfort, selecting the Wind-Free comfort mode afterwards
        # put the unit back into Cool. The appliance is entitled to do that (AI
        # Comfort manages the fan itself, so asking for a specific comfort mode is a
        # contradiction it resolves its own way), but the Flow should not report
        # success for a setting that is no longer in effect.
        #
        # So everything requested is re-checked once all of it has been applied, and
        # anything that drifted is re-applied. Bounded, because two settings that
        # genuinely cannot hold together would otherwise be pushed back and forth
        # forever; when the rounds run out the card fails and names what would not
        # stay, which is how the user learns the combination is impossible rather
        # than being handed a state they did not ask for.
        await self._reconcile(device, wanted)

    # Each operating mode honours only some of the other settings, and the ones it
    # does not are still accepted on the wire and answered without a rejection flag
    # — which is how a Flow could ask for something and be told it worked. The
    # matrix is in registry/ac_mode_matrix.py, reported by the owner from the
    # appliance's own interface mode by mode.
    #
    # The operating mode wins and anything it will not honour is dropped. Not
    # attempted, because attempting it either does nothing or, for the comfort
    # mode, silently changes the mode the user asked for — the bug this card exists
    # to stop. Not an error either: an action card cannot report a partial success,
    # and failing the Flow over a step the appliance was never going to honour is
    # worse than not taking it.

    def _drop_what_the_mode_will_not_take(self, device, wanted):
        requested = {name: value for name, _capability, value in wanted}
        # The mode this run ends in: the one being set, or the one already on the
        # appliance when the card leaves it alone. Read after the refresh above, so
        # it is what the appliance holds rather than a cache up to five minutes old.
        mode = requested.get("mode") or device.get_capability_value(
            "localthings_ac_mode")

        kept = []
        for step in wanted:
            name, _capability, value = step
            if name in ("power", "mode") or ac_mode_matrix.accepts(mode, name, value):
                kept.append(step)
                continue
            self.log(
                f"{name}={value!r} skipped: {mode} does not accept it "
                f"(see registry/ac_mode_matrix.py); the operating mode wins"
            )
        return kept

    _AC_RECONCILE_ROUNDS = 2

    async def _reconcile(self, device, wanted) -> None:
        for _round in range(self._AC_RECONCILE_ROUNDS):
            await device.refresh_now()
            drifted = [
                (name, capability, value) for name, capability, value in wanted
                if not self._value_matches(
                    device.get_capability_value(capability), value)
            ]
            if not drifted:
                return
            for _name, capability, value in drifted:
                self.log(f"{capability} drifted after a later setting; re-applying")
                await self._apply_step(device, capability, value, strict=False)

        await device.refresh_now()
        still = [
            name for name, capability, value in wanted
            if not self._value_matches(device.get_capability_value(capability), value)
        ]
        if still:
            raise RuntimeError(i18n.translate(
                "error.settings_conflict", await compat.ui_language(self.homey),
                settings=", ".join(still)))

    # A write the appliance accepts and then undoes needs re-sending, and the only
    # way to know is to look. Measured on the reporting unit: turn it on and set the
    # mode about three seconds later, and the write is acknowledged and then
    # overwritten by the mode the appliance restores for itself as it starts. That is
    # the setting the reported Flow lost — it is the one that runs first after
    # "turn on".
    _AC_SETTLE_S = 2.5
    # Four rather than three, so the last write lands past the power-on window
    # `_apply_step` documents below: attempts leave at roughly 0s, 2.5s, 5s and
    # 7.5s plus a re-read each, and a unit measured 2026-08-09 refused a comfort
    # mode until 6-8s after its power write was acknowledged.
    _AC_ATTEMPTS = 4

    async def _apply_step(self, device, capability: str, value, strict=True) -> bool:
        """Write one setting and confirm the appliance kept it, re-sending if not.

        Preferred over waiting a fixed time after powering on: how long a unit takes
        to finish restoring itself is not something this app can know, and a delay
        long enough to be safe would be charged to every Flow that does not need it.

        **A refusal is retried, not raised.** It used to abort the whole card on the
        first attempt, because a rejected write raises out of the capability
        listener, and that is precisely what a unit that has just been switched on
        does: measured 2026-08-09 on the 손님방 air conditioner, writing `Speed`
        while it was off answered `controlResponse result False`, and three units
        that succeeded in the same minute did so 6-8 seconds after their power write
        landed. Nothing advertises this — `/mode/convenient/vs/0` lists all six
        comfort modes whether the unit is on or off, and keeps listing them right
        through the transition — so the supported list cannot be consulted to avoid
        it, and the only options are to retry or to fail a Flow that asked for a
        combination the appliance accepts a moment later.

        Bounded by the same attempt budget, so a write the appliance will never take
        still ends as an error rather than a loop; it just costs four attempts to
        get there instead of one. The induction cooktop is the case that matters
        for, and it does not use this path.
        """
        language = await compat.ui_language(self.homey)
        for attempt in range(self._AC_ATTEMPTS):
            try:
                await device.trigger_capability_listener(capability, value)
            except NeverOffered:
                raise       # such as Turbo on a unit without it: waiting adds nothing
            except Exception as exc:
                # Distinguished from "accepted but did not stick" only in the log:
                # both mean the setting is not in effect, and both are answered by
                # waiting and asking again.
                self.log(
                    f"{capability}={value!r} refused "
                    f"(attempt {attempt + 1}/{self._AC_ATTEMPTS}): {exc}"
                )
                if attempt + 1 >= self._AC_ATTEMPTS:
                    if not strict:
                        return False
                    raise
                await asyncio.sleep(self._AC_SETTLE_S)
                await device.refresh_now()
                continue
            await asyncio.sleep(self._AC_SETTLE_S)
            # Re-read before deciding, and before the next step: both need to see
            # what the appliance actually holds, not what was asked for.
            await device.refresh_now()
            if self._value_matches(device.get_capability_value(capability), value):
                return True
            self.log(
                f"{capability}={value!r} did not stick "
                f"(attempt {attempt + 1}/{self._AC_ATTEMPTS}); re-sending"
            )
        if not strict:
            # Reconciliation calls it this way: a setting that will not stay there
            # is a conflict with another setting, not a unit that is still booting,
            # and that is what the caller reports.
            return False
        raise RuntimeError(i18n.translate(
            "error.setting_not_applied", language,
            capability=capability, value=value))

    @staticmethod
    def _value_matches(current, wanted) -> bool:
        if current is None:
            return False
        if isinstance(wanted, bool) or isinstance(current, bool):
            return bool(current) == bool(wanted)
        if isinstance(wanted, (int, float)):
            try:
                # A Fahrenheit unit holds whole degrees, so the nearest it can come
                # to the Celsius asked for is up to 0.28 away plus rounding. Still
                # under the half degree that separates two settings on a Celsius one.
                return abs(float(current) - float(wanted)) < 0.35
            except (TypeError, ValueError):
                return False
        return str(current) == str(wanted)

    # --- pairing ----------------------------------------------------------

    async def on_pair(self, session) -> None:
        self._session = session
        session.set_handler("get_state", self._on_get_state)
        session.set_handler("report_env", self._on_report_env)
        session.set_handler("discover_start", self._on_discover_start)
        session.set_handler("discover_status", self._on_discover_status)
        session.set_handler("resolve_name", self._on_resolve_name)
        session.set_handler("owner_identity", self._on_owner_identity)
        job = self._offer_job(session, self._pair_with_key)
        session.set_handler("probe", functools.partial(self._on_probe, job))

    async def _language(self, data=None) -> str:
        """The UI language, preferring what the view just reported.

        A view resolves it from its own Homey object, which knows the user's language;
        the Python i18n manager reports the *app's* and answers 'en' regardless. What
        the view reports is also remembered, so messages raised later — from a poll
        loop, with no view in sight — can still be in the right language.
        """
        reported = ((data or {}).get("language") or "").strip()
        if reported:
            await compat.remember_ui_language(self.homey, reported)
            return reported[:2].lower()
        return await compat.ui_language(self.homey)

    # --- owner key --------------------------------------------------------

    def _offer_job(self, session, connect_with_key) -> _Job:
        """One view's background job, with the two handlers every view needs.

        `job_status` collects whatever the job ran. `owner_key_start` checks what was
        typed and runs `connect_with_key(host, owner_key, language, report)`.
        """
        job = _Job()

        async def start(data=None, **_):
            data = data or {}
            language = await self._language(data)
            host = self._typed_host(data, language)
            try:
                owner_key = OwnerKey(data.get("identity"), data.get("key"))
            except InvalidOwnerKey as exc:
                raise ValueError(i18n.translate(exc.error_key, language)) from None
            self.log(f"connecting to {host} with an owner key")
            return job.start(self._outcome(
                f"owner key on {host}", language,
                connect_with_key, host, owner_key, language, job.report), language)

        async def status(data=None, **_):
            return job.status((data or {}).get("attempt"))

        session.set_handler("owner_key_start", start)
        session.set_handler("job_status", status)
        return job

    @staticmethod
    def _typed_host(data, language: str) -> str:
        """The address the view sent, or ValueError with what to tell the user."""
        typed = str((data or {}).get("host") or "").strip()
        if not typed:
            raise ValueError(i18n.translate("error.host_required", language))
        try:
            return discovery.parse_host(typed)
        except ValueError:
            raise ValueError(
                i18n.translate("error.host_invalid", language, host=typed)) from None

    @staticmethod
    def _explain(failure: probe.ProbeFailure, language: str) -> str:
        """The sentence for `failure`, with what silence may mean across subnets."""
        text = i18n.translate(failure.error_key, language, **failure.params)
        if (failure.error_key in probe.SILENT
                and discovery.other_subnet(str(failure.params.get("host") or ""))):
            text += " " + i18n.translate("error.other_subnet", language)
        return text

    async def _outcome(self, what: str, language: str, work, *args) -> dict:
        """`work(*args)` as `{"result": …}`, or `{"error": …}` with a sentence to show.

        An exception nobody worded is named by its type alone: its text may quote the
        owner key.
        """
        try:
            return {"result": await work(*args)}
        except probe.ProbeFailure as failure:
            # probe() names the message rather than rendering it, because it is blocking
            # and knows nothing about who is looking. The detail it carries is for the
            # log; the user gets the sentence for their own failure.
            self.log(f"{what} failed: {failure}")
            return {"error": self._explain(failure, language)}
        except ValueError as exc:
            return {"error": str(exc)}
        except Exception as exc:
            self.log(f"{what} failed: {type(exc).__name__}")
            return {"error": type(exc).__name__}

    async def _pair_with_key(self, host, owner_key, language, report) -> dict:
        result = await self._probe(host, "", "", owner_key, report=report)
        return await self._describe(host, result, language, owner_key)

    @contextlib.asynccontextmanager
    async def _turn(self, host: str, report=None):
        """Held while one of the drivers connects to `host`, from the same source port."""
        locks = _TURNS.setdefault(asyncio.get_running_loop(), {})
        lock = locks.setdefault(host, asyncio.Lock())
        if lock.locked() and report is not None:
            report(stage="waiting")
        async with lock:
            yield

    async def _probe(self, host: str, *credentials, report=None, device=None,
                     patient=False) -> dict:
        """`probe.probe`, one at a time per address.

        A view that was closed leaves its attempt running, and a second one to the same
        appliance would share its fixed source port and fail for that reason. So would
        one to the address `device` is connected to, unless its session steps aside.

        `patient` is for one address somebody typed: a timeout is then followed by the
        slower way of connecting that some appliances need.
        """
        async with self._turn(host, report):
            if device is not None and host == (device.get_store() or {}).get(STORE_HOST):
                owner_key = credentials[2] if len(credentials) > 2 else None
                return await device.probe_here(
                    host, *credentials[:2], owner_key, report or (lambda **_: None),
                    **({"fragmented": None} if patient else {}))
            keywords = {} if report is None else {"report": report}
            if patient:
                keywords["fragmented"] = None
            call = probe.probe if device is None else device.probe_call
            return await self._run(functools.partial(
                call, host, *credentials, **keywords))

    async def _on_owner_identity(self, data=None, **_) -> dict:
        """The owner identity an appliance reports, to fill the field with."""
        host = ((data or {}).get("host") or "").strip()
        return {"identity": await self._run(probe.owner_identity, host) if host else ""}

    async def _credentials(self) -> tuple[str, str]:
        return (
            await compat.setting_get(self.homey, SETTING_LEAF_CERT),
            await compat.setting_get(self.homey, SETTING_LEAF_KEY),
        )

    async def _on_get_state(self, data=None, **_) -> dict:
        """Lets the view send the user to app settings instead of failing at
        Connect when no certificate has been configured yet."""
        cert_pem, key_pem = await self._credentials()
        language = await compat.ui_language(self.homey)
        # Logged because "the certificate is stored but pairing says otherwise"
        # is otherwise indistinguishable from "it was never stored".
        self.log(
            f"pair get_state: cert={len(cert_pem)}B key={len(key_pem)}B "
            f"language={language}"
        )
        # The subnet base lets the manual-entry field prefill everything but the
        # last octet. Resolved here rather than in the view, which has no way to
        # ask: a webview sees Homey's address, not the Homey's own LAN interface.
        # A failure must not block pairing, so it falls back to no prefix and the
        # view asks for a whole address.
        try:
            subnet, own = discovery.local_subnet()
            if not own:
                subnet = ""     # a guess, and this one would be put in front of the user
        except Exception as exc:
            self.log(f"subnet detection failed: {exc}")
            subnet = ""

        return {
            "has_credentials": bool(cert_pem and key_pem),
            "language": language,
            "subnet": subnet,
        }

    def _taken_names(self) -> set:
        """Names already in use by this driver's devices.

        Homey does not disambiguate duplicate names and a device cannot rename itself
        — there is no set_name — so this is where it has to happen.
        """
        names = set()
        try:
            devices = self.get_devices()
        except Exception:
            return names
        for device in devices:
            try:
                name = device.get_name()
            except Exception:
                continue
            if name:
                names.add(str(name))
        return names

    def _unique_name(self, base: str) -> str:
        """`base`, or `base 2`, `base 3`, ... if that name is taken.

        Only a collision gets a suffix: someone with one air conditioner should not
        have to look at a number. Four of them, added in a row, need telling apart
        long enough to be renamed, and a count does that without embedding an address
        that stops being true the moment DHCP moves the appliance.
        """
        taken = self._taken_names()
        if base not in taken:
            return base
        # Bounded: a house with 99 of one appliance type is not the case to optimise
        # for, and an unbounded loop here would hang pairing rather than fail it.
        for index in range(2, 100):
            candidate = f"{base} {index}"
            if candidate not in taken:
                return candidate
        return base

    async def _on_resolve_name(self, data=None, **_) -> dict:
        """A unique name, resolved now rather than when the appliance was found.

        Discovery builds each device payload while scanning, before anything has been
        created, so every air conditioner in one sweep would carry the same name. The
        view asks for the name immediately before creating the device, when what
        already exists is known.
        """
        base = str((data or {}).get("name") or "").strip()
        if not base:
            return {"name": ""}
        return {"name": self._unique_name(base)}

    def _paired_identity(self) -> tuple[set, set]:
        """(hosts, serials) already paired.

        Both are needed. The host skips the sweep cheaply, but a device whose
        address changed via DHCP would still answer on a new one, and the serial is
        what actually identifies it — it is the device's data id, so pairing the
        same unit twice is impossible anyway; offering it is just misleading.

        Of all the drivers: a search that connects to a paired TV takes its connection
        away, since the source port is chosen by address.
        """
        hosts, serials = set(), set()
        devices = []
        for driver_id in DRIVERS:
            with contextlib.suppress(Exception):
                devices += (self.get_devices() if driver_id == self.DRIVER_ID else
                            self.homey.drivers.get_driver(driver_id).get_devices())
        for device in devices:
            try:
                store = device.get_store() or {}
            except Exception:
                store = {}
            host = store.get(STORE_HOST)
            if host:
                hosts.add(str(host))
            serial = store.get(STORE_SERIAL)
            if serial:
                serials.add(str(serial))
            try:
                data_id = (device.get_data() or {}).get("id")
            except Exception:
                data_id = None
            if data_id:
                serials.add(str(data_id))
        return hosts, serials

    # Discovery runs as a background job polled by the view, not as one call.
    # Homey.emit has a hard 30s timeout and a full scan takes one to two minutes,
    # so a synchronous handler cannot finish — the same constraint the reference
    # Python app hits with its settings API. Polling also lets appliances appear as
    # they are identified instead of all at once at the end.

    def _reset_discovery(self) -> None:
        self._discovery = {
            "running": True,
            "phase": "sweeping",
            "host": None,
            "index": 0,
            "total": 0,
            "appliances": [],
            "unidentified": [],
            "scanned": None,
            "error": None,
        }

    async def _on_discover_start(self, data=None, **_) -> dict:
        state = getattr(self, "_discovery", None)
        if state and state.get("running"):
            # Already scanning — hand back the live state rather than starting a
            # second sweep over the same subnet.
            return self._snapshot()

        language = await self._language(data)
        cert_pem, key_pem = await self._credentials()
        if not cert_pem or not key_pem:
            raise ValueError(i18n.translate("error.no_credentials", language))
        self._reset_discovery()
        # Held in an attribute: a task referenced only by the loop's transient set can
        # be garbage-collected, which would abandon a scan halfway with the view still
        # polling a job that no longer runs.
        self._discovery_task = asyncio.create_task(
            self._run_discovery(cert_pem, key_pem, language)
        )
        return self._snapshot()

    async def _on_discover_status(self, data=None, **_) -> dict:
        return self._snapshot()

    def _snapshot(self) -> dict:
        state = getattr(self, "_discovery", None) or {"running": False}
        return dict(state)

    async def _run_discovery(self, cert_pem: str, key_pem: str, language: str) -> None:
        state = self._discovery
        try:
            paired, paired_serials = self._paired_identity()
            base, own = discovery.local_subnet()
            state["scanned"] = f"{base}.0/24"
            self.log(
                f"discovery sweeping {base}.0/24 "
                f"(own {own}, {len(paired)} already paired)"
            )
            candidates = await discovery.sweep(skip=paired)
            self.log(
                f"discovery: {len(candidates)} responded: {[h for h, _ in candidates]}"
            )

            state["phase"] = "identifying"
            state["total"] = len(candidates)

            for index, (host, port) in enumerate(candidates, start=1):
                state["index"] = index
                state["host"] = host
                try:
                    entry = await self._identify(host, cert_pem, key_pem, language)
                except Exception as exc:
                    self.log(f"discovery: {host}:{port} not identified: {exc}")
                    # Reported rather than dropped. A responder that will not complete
                    # a handshake is usually another vendor's DTLS device, but it can
                    # also be a Samsung appliance this app cannot talk to, and the
                    # user can only tell those apart with the hint.
                    state["unidentified"].append({
                        "host": host,
                        "port": port,
                        "reason": str(exc)[:200],
                        # Named only where the cause is certain and is not "this is
                        # some other vendor's device", which most of these are.
                        "message": i18n.translate(exc.error_key, language, **exc.params)
                        if getattr(exc, "error_key", "") in probe.NAMED_IN_DISCOVERY
                        else None,
                        "needs_owner_key": getattr(exc, "error_key", "")
                        == probe.OWNER_KEY_REQUIRED,
                        **await self._vendor_hint(host),
                    })
                    continue
                # Re-checked here rather than trusting the pre-sweep host list: a
                # device created moments ago may not be back from get_devices() yet,
                # which is how an already-added appliance can reappear in a repeat
                # scan. The serial settles it.
                if entry.get("serial") and entry["serial"] in paired_serials:
                    self.log(f"discovery: {host} already paired ({entry['serial']})")
                    continue
                # Appended as it lands, so the view can show it immediately.
                state["appliances"].append(entry)

            self.log(
                f"discovery identified {len(state['appliances'])} of {len(candidates)}"
            )
        except Exception as exc:
            state["error"] = str(exc)
            self.log(f"discovery failed: {exc}")
        finally:
            state["phase"] = "done"
            state["host"] = None
            state["running"] = False

    async def _vendor_hint(self, host: str) -> dict:
        """MAC prefix for a host, via Homey's ARP lookup. Best effort."""
        try:
            mac = self.homey.arp.get_mac(host)
            if hasattr(mac, "__await__"):
                mac = await mac
        except Exception:
            return {"oui": "", "is_samsung": None}
        return discovery.vendor_hint(mac)

    async def _identify(self, host: str, cert_pem: str, key_pem: str,
                        language: str) -> dict:
        """Probe one address and describe what it is."""
        result = await self._probe(host, cert_pem, key_pem)
        resources = result["resources"]
        reg = self._registry_for(result, language)
        identity = read_identity(resources)
        entry = {
            "host": host,
            "port": result["port"],
            "serial": result["serial"],
            "model": identity["model"].split("|")[0] or identity["description"],
            "recognised": reg is not None,
            "resource_count": len(resources),
        }
        if reg is not None:
            entry["registry"] = reg.name
            entry["title"] = reg.title(language)
            entry["capability_count"] = len(reg.capabilities(resources))
            entry["device"] = self._device_payload(host, result, reg, language)
        return entry

    def _registry_for(self, result: dict, language: str):
        """The mapping for what was probed, or None if there is none.

        Raises for a type that another of this app's drivers pairs, naming that one.
        """
        reg = registry.resolve(result["resources"], result.get("device_types") or ())
        if reg is not None and reg.driver != self.DRIVER_ID:
            raise ValueError(i18n.translate(
                "error.other_driver", language, kind=reg.title(language),
                driver=i18n.translate(f"driver.{reg.driver}", language)))
        return reg

    def _device_payload(self, host: str, result: dict, reg, language: str,
                        owner_key: OwnerKey | None = None) -> dict:
        """The createDevice payload. Shared by discovery and manual entry so the
        two cannot drift apart. With an owner key it carries that too, and must not be
        logged."""
        resources = result["resources"]
        identity = read_identity(resources)
        model = identity["model"].split("|")[0] or identity["description"]
        return {
            # The appliance type alone. The address used to be appended to keep four
            # air conditioners apart in the list, but it is the wrong thing to carry
            # in a name the user then lives with — it is already on the device's
            # advanced settings, kept current when DHCP moves the appliance, and a
            # name containing a stale address is worse than no address at all.
            "name": self._unique_name(reg.title(language)),
            "data": {"id": result["serial"]},
            "store": {
                STORE_HOST: host,
                STORE_PORT: result["port"],
                STORE_SERIAL: result["serial"],
                **({STORE_FRAGMENTED: True} if result.get("fragmented") else {}),
                **({} if owner_key is None else {
                    **owner_key.to_store(),
                    STORE_READ_MODE: result["read_mode"],
                    STORE_EPHEMERAL_PORT: result["ephemeral_source_port"],
                }),
            },
            "settings": {
                "host": host,
                "port": str(result["port"]),
                "model": model,
                "serial": str(result["serial"]),
                "status": "",
                "poll_interval": 30,
            },
            "capabilities": reg.capabilities(resources),
            "capabilitiesOptions": reg.capability_options(resources, language),
            "class": reg.device_class,
        }

    # --- repair -----------------------------------------------------------
    #
    # Three things break a working device and none of them should need re-pairing,
    # because the appliance is the same appliance: the certificate expires, the
    # address changes in a way automatic relocation could not resolve, or the unit
    # was simply unreachable when Homey last tried.

    async def on_repair(self, session, device=None) -> None:
        # The device is bound to *this* session rather than parked on the driver.
        # It used to live in self._repair_device, which two repair sessions open at
        # once would share: the second to open would win, and the first webview's
        # "set the address by hand" would then move the second appliance to it.
        session.set_handler(
            "repair_state", self._for_session(self._on_repair_state, device))
        session.set_handler("owner_identity", self._on_owner_identity)

        async def connect(host, owner_key, language, report):
            target = self._repair_target(None, device)
            confirm = self._latest_repair(target, language)
            async with self._turn(host, report):
                result = await target.use_owner_key(owner_key, host, report, confirm)
            self.log(f"repair: {target.get_name()} now uses an owner key at "
                     f"{host}:{result['port']}")
            return {"host": host, "port": result["port"]}

        job = self._offer_job(session, connect)
        for name, handler in (
            ("repair_test", self._on_repair_test),
            ("repair_find", self._on_repair_find),
            ("repair_host", self._on_repair_host),
        ):
            session.set_handler(
                name, self._for_session(self._in_job(job, handler), device))

    def _in_job(self, job, handler):
        """`handler`, run in `job` and collected with `job_status`.

        Searching probes one address after another, and a single address can already
        outlast `Homey.emit`.
        """
        async def collected(device, data):
            try:
                return {"result": await handler(device, data, job.report)}
            except Exception as exc:
                return {"error": str(exc)[:200]}

        async def run(device, data=None):
            return job.start(collected(device, data), await self._language(data))

        return run

    def _latest_repair(self, device, language):
        """A check that raises once a later repair of `device` has started.

        A closed view does not stop its search, and that must not move the device again
        after the user has repaired it from a new one.
        """
        repairs = self.__dict__.setdefault("_repairs", weakref.WeakKeyDictionary())
        mine = repairs[device] = object()

        def confirm():
            if repairs.get(device) is not mine:
                raise ValueError(i18n.translate("error.repair_superseded", language))

        return confirm

    def _for_session(self, handler, device):
        async def run(data=None, **_):
            return await handler(self._repair_target(data, device), data)

        return run

    def _repair_target(self, data=None, device=None):
        """The device being repaired.

        Taken from on_repair where the SDK provides it, and from the handler payload
        otherwise — the argument's presence is not something this app can rely on
        across SDK versions.
        """
        if device is not None:
            return device
        device_id = (data or {}).get("device_id")
        if device_id:
            for candidate in self.get_devices():
                try:
                    if candidate.get_data().get("id") == device_id:
                        return candidate
                except Exception:
                    continue
        raise ValueError(_REPAIR_NO_DEVICE)

    async def _device_credentials(self, device) -> tuple | None:
        """What `probe.probe` needs after the host to reach this device, or None."""
        owner_key = OwnerKey.from_store(device.get_store())
        cert_pem, key_pem = await self._credentials()
        if owner_key is not None:
            return cert_pem, key_pem, owner_key
        return (cert_pem, key_pem) if cert_pem and key_pem else None

    async def _on_repair_state(self, device, data=None) -> dict:
        await self._language(data)
        store = device.get_store() or {}
        cert_pem, key_pem = await self._credentials()
        certificate = {"configured": bool(cert_pem and key_pem)}
        if certificate["configured"]:
            try:
                certificate.update(await self._run(cert.inspect_leaf, cert_pem, key_pem))
                certificate["valid"] = True
            except cert.InvalidCredentials as exc:
                certificate.update({"valid": False, "error": str(exc)})
        return {
            "language": await compat.ui_language(self.homey),
            "name": device.get_name(),
            "host": store.get(STORE_HOST),
            "port": store.get(STORE_PORT),
            "serial": store.get(STORE_SERIAL),
            "available": bool(device.get_available()),
            "certificate": certificate,
            # Whether, never what.
            "owner_key": OwnerKey.from_store(store) is not None,
        }

    async def _on_repair_test(self, device, data=None, report=None) -> dict:
        """Read /device/0 at the stored address and confirm it is still this unit.

        Reporting a serial mismatch matters as much as reporting a failure: it is the
        case where everything looks connected but the device is driving a different
        appliance.
        """
        store = device.get_store() or {}
        host = store.get(STORE_HOST)
        credentials = await self._device_credentials(device)
        if credentials is None:
            return {"ok": False, "reason": "no_credentials"}
        try:
            result = await device.check_now()
        except Exception as exc:
            cause = device.known_cause(exc)
            if cause:
                return {"ok": False, "reason": "probe_failed", "detail": cause}
            return {"ok": False, "reason": "unreachable", "detail": str(exc)[:200]}

        expected = str(store.get(STORE_SERIAL) or "")
        found = str(result["serial"])
        if expected and ":" not in expected and found != expected:
            return {"ok": False, "reason": "wrong_device",
                    "expected": expected, "found": found, "host": host}
        return {"ok": True, "host": host, "port": result["port"], "serial": found}

    async def _on_repair_find(self, device, data=None, report=None) -> dict:
        """Sweep for this appliance by serial and re-point the device at it."""
        store = device.get_store() or {}
        serial = str(store.get(STORE_SERIAL) or "")
        if not serial or ":" in serial:
            return {"ok": False, "reason": "no_serial"}
        credentials = await self._device_credentials(device)
        if credentials is None:
            return {"ok": False, "reason": "no_credentials"}

        confirm = self._latest_repair(
            device, await compat.ui_language(self.homey))
        failure = None
        found = await discovery.sweep_for(str(store.get(STORE_HOST) or ""))
        for index, (host, _port) in enumerate(found, start=1):
            if report is not None:
                report(stage="checking", host=host, index=index, total=len(found))
            try:
                result = await self._probe(host, *credentials, device=device)
            except Exception as exc:
                if host == store.get(STORE_HOST) and isinstance(exc, probe.ProbeFailure):
                    failure = exc
                continue
            if str(result["serial"]) != serial:
                continue
            confirm()
            await device.adopt_access(result)
            await self._repoint(device, host, result["port"])
            return {"ok": True, "host": host, "port": result["port"]}
        if failure is not None:
            # Something is still at the address this appliance had, and says why not.
            self.log(f"repair search: {store.get(STORE_HOST)} failed: {failure}")
            return {"ok": False, "reason": "probe_failed", "detail": self._explain(
                failure, await compat.ui_language(self.homey))}
        return {"ok": False, "reason": "not_found"}

    async def _on_repair_host(self, device, data=None, report=None) -> dict:
        """Re-point at an address the user supplies, after checking it is this unit."""
        language = await compat.ui_language(self.homey)
        host = self._typed_host(data, language)
        credentials = await self._device_credentials(device)
        if credentials is None:
            return {"ok": False, "reason": "no_credentials"}
        confirm = self._latest_repair(device, language)
        try:
            result = await self._probe(
                host, *credentials, report=report, device=device, patient=True)
        except probe.ProbeFailure as failure:
            # A new reason rather than 'unreachable': the view's own text for that one
            # says to check the address, which is wrong advice for a refused
            # certificate. An unrecognised reason falls through to `detail` there, so
            # the specific sentence reaches the user with no view change.
            self.log(f"repair probe {host} failed: {failure}")
            return {"ok": False, "reason": "probe_failed",
                    "detail": self._explain(failure, language)}
        except Exception as exc:
            return {"ok": False, "reason": "unreachable", "detail": str(exc)[:200]}

        expected = str((device.get_store() or {}).get(STORE_SERIAL) or "")
        found = str(result["serial"])
        if expected and ":" not in expected and found != expected:
            # Pointing a device at a different appliance would silently make it
            # control the wrong thing, so this is refused rather than confirmed.
            return {"ok": False, "reason": "wrong_device",
                    "expected": expected, "found": found}
        confirm()
        await device.adopt_access(result)
        await self._repoint(device, host, result["port"])
        return {"ok": True, "host": host, "port": result["port"]}

    async def _repoint(self, device, host: str, port: int) -> None:
        """Move the device, session and all, not just its stored address.

        This used to write the two store keys directly and report success. Nothing
        re-reads the store — the SDK has no store-change hook and `Device.on_init`
        reads it once — so the running device kept polling the old address and kept
        showing it in the advanced settings, and the repair only took effect on the
        next app restart. `Device.move_to` is what the automatic relocation already
        used; both paths now go through it.

        Failures are raised rather than logged. A repair that could not move the
        device but said it had is worse than one that says it failed.
        """
        await device.move_to(host, port)
        self.log(f"repair: {device.get_name()} re-pointed at {host}:{port}")

    async def _on_report_env(self, data=None, **_) -> dict:
        """Record what the pairing webview sees, so it can be inspected without a
        dev session.

        `homey app run` replaces the installed app and removes it when the run
        ends, which costs the user their paired devices — too expensive a price for
        reading one log line. This lands in app settings and is surfaced by the
        diagnostics endpoint instead.
        """
        import json

        try:
            await compat.setting_set(
                self.homey, SETTING_PAIR_ENV, json.dumps(data or {})[:2000]
            )
        except Exception as exc:
            self.log(f"storing pair env failed: {exc}")
        await compat.remember_ui_language(self.homey, (data or {}).get("resolved"))
        self.log(f"pair env: {data}")
        return {"ok": True}

    async def _on_probe(self, job, data=None, **_) -> dict:
        """Start adding the appliance at an address with the certificate."""
        data = data or {}
        language = await self._language(data)
        host = self._typed_host(data, language)

        cert_pem, key_pem = await self._credentials()
        if not cert_pem or not key_pem:
            raise ValueError(i18n.translate("error.no_credentials", language))

        self.log(f"probing {host}")
        return job.start(self._outcome(
            f"probe {host}", language, self._pair_with_certificate,
            host, cert_pem, key_pem, language, job.report), language)

    async def _pair_with_certificate(self, host, cert_pem, key_pem, language,
                                     report) -> dict:
        try:
            result = await self._probe(
                host, cert_pem, key_pem, report=report, patient=True)
        except probe.ProbeFailure as failure:
            if failure.error_key != probe.OWNER_KEY_REQUIRED:
                raise
            self.log(f"probe {host} failed: {failure}")
            return {
                "owner_key_required": True,
                "message": i18n.translate(
                    failure.error_key, language, **failure.params),
                "identity": await self._run(probe.owner_identity, host),
            }
        return await self._describe(host, result, language)

    async def _describe(self, host: str, result: dict, language: str,
                        owner_key: OwnerKey | None = None) -> dict:
        """What the pairing view needs to add the appliance at `host`, or to report it."""
        resources = result["resources"]
        reg = self._registry_for(result, language)
        identity = read_identity(resources)
        model = identity["model"].split("|")[0] or identity["description"]

        if reg is None:
            # Deliberately not a hard error: the appliance is reachable, and its
            # /device/0 is exactly what adding support needs. Hand the user a
            # ready-to-send report rather than asking them to describe the device —
            # a model number alone is not enough to map anything, which is why the
            # range hood shipped with every field name guessed wrong.
            self.log(f"unrecognised appliance {model}, {len(resources)} resources")
            return {
                "recognised": False,
                "model": model,
                "resource_count": len(resources),
                "report": support.report(
                    resources,
                    model=model,
                    port=result.get("port"),
                    app_version=(self.homey.manifest or {}).get("version"),
                ),
                "issue_url": _ISSUE_URL,
            }

        # The search list filters out what is already paired; entering an address by
        # hand skipped that check, so Homey was left to reject the duplicate at
        # createDevice — and its rejection is a structured object, which the view
        # could only render as an unattributed error. Say it here instead.
        _, paired_serials = self._paired_identity()
        if str(result["serial"]) in paired_serials:
            raise ValueError(i18n.translate(
                "error.already_paired", language, host=host, model=model))

        capabilities = reg.capabilities(resources)
        unbound = registry.unbound_hrefs(resources, reg)
        self.log(
            f"{model} -> {reg.name}, {len(capabilities)} capabilities, "
            f"{len(unbound)} unbound resources"
        )

        return {
            "recognised": True,
            "model": model,
            "registry": reg.name,
            "capability_count": len(capabilities),
            "device": self._device_payload(host, result, reg, language, owner_key),
        }

    async def _run(self, fn, *args):
        """Everything in lib/ is blocking; keep it off the event loop."""
        return await asyncio.get_running_loop().run_in_executor(None, fn, *args)

