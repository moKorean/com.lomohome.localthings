"""One paired Samsung appliance.

Holds a sustained DTLS session, keeps capability values current, and writes
changes straight to the appliance — the equivalent of the reference integration's
coordinator plus its observe manager.

State arrives by CoAP OBSERVE (push) once the device proves it actually notifies,
and by polling until then. Push is earned rather than assumed: a device can accept
a subscription and never notify, which would look healthy while going stale. A slow
summary sweep continues even on push, because a missed notification is otherwise
invisible.
"""

import asyncio
import contextlib
import copy
import functools
import time
import weakref

from homey import device

from lib import compat, discovery, i18n, probe, registry
from lib.const import (
    CONFIRM_ATTEMPTS,
    CONFIRM_WAIT_S,
    DRIVERS,
    OBSERVE_GRACE_S,
    OBSERVE_REFRESH_S,
    OBSERVE_RETRY_S,
    OBSERVE_SUBSCRIBE_SPACING_S,
    OBSERVE_SUCCESS_FRACTION,
    OBSERVE_SWEEP_INTERVAL_S,
    POLL_INTERVAL_S,
    RELOCATE_AFTER_FAILURES,
    RELOCATE_AGAIN_MAX_S,
    RELOCATE_AGAIN_S,
    SETTING_LEAF_CERT,
    SETTING_LEAF_KEY,
    STORE_EPHEMERAL_PORT,
    STORE_FRAGMENTED,
    STORE_HOST,
    STORE_PORT,
    STORE_READ_MODE,
    STORE_SERIAL,
    UNAVAILABLE_AFTER_FAILURES,
    URGENT_WAIT_S,
    WRITE_SETTLE_S,
)
from lib.owner_key import OwnerKey
from lib.registry import courses, fridge_doors
from lib.registry.base import NeverOffered, ValueNotAdvertised
from lib.registry.shared import is_door
from lib.resources import read_serial
from lib.session import Session, WriteRefused

ITEMS_FIELD = "x.com.samsung.da.items"
OPTIONS_FIELD = "x.com.samsung.da.options"
ITEM_ID = "x.com.samsung.da.id"

# {event loop: lock}, held by the one device that is searching the network.
_SEARCHING = weakref.WeakKeyDictionary()


def _replaces_on_notify(href: str) -> bool:
    """Whether a pushed update for `href` replaces the cached rep instead of
    merging into it.

    Merging is the right default: a notification can carry only the fields that
    changed, so an absent key means "unchanged, keep what we had". `/alarms/vs/0`
    is the resource where that reasoning runs backwards, because **its empty state
    is an empty rep**. Measured here, not inferred: all three refrigerators report

        "/alarms/vs/0": {}

    with nothing wrong, so `{}` is what the board says when it has no alarm to
    report. Merged, that is a no-op — the alarm that was there stays in the cache
    for as long as the app runs, surviving the appliance clearing it and every
    power cycle, because only a poll rebuilds the rep wholesale and a device on
    push polls just a summary sweep.

    Deliberately narrow. "An empty rep always replaces" would be the tempting
    generalisation and it is not supported: nothing has been measured about what an
    empty notification means on any other resource, and guessing would blank a tile
    on the strength of a keep-alive. One resource, one measurement, one rule.

    Matched on the whole `alarms` segment rather than a suffix. A suffix test reads
    the same and quietly claims anything ending in those letters — no
    `/kimchialarms/vs/0` exists on any dump, so that would have been a misfire
    waiting for a resource nobody has measured, on the one code path whose job is
    to throw the cache away.
    """
    segments = href.strip("/").split("/")
    return len(segments) >= 3 and segments[-3:-1] == ["alarms", "vs"]


def _fold_write_into(cached: dict, body: dict) -> None:
    """Apply a write payload to the cached representation, in place, without
    discarding the fields the payload did not mention.

    A plain `dict.update` looks right and silently truncates. Samsung's
    list-shaped resources are written by sending one entry carrying only the id
    and the field being changed — a setpoint write sends

        {"...items": [{"...id": "0", "...desired": "28.0"}]}

    and `update` replaces the whole list with that, so until the next poll the
    cached entry has lost `current`, `minimum`, `maximum` and `increment`.
    Measured consequences on the air conditioner: `measure_temperature` reads
    None so the current-temperature tile goes blank, and the setpoint's options
    collapse to `{}` so the slider loses its range and step. A second write in the
    same Flow is then formatted with no increment to snap to.

    Entries are matched on their id rather than by position: nothing guarantees a
    write payload lists them in the order the device reports them.
    """
    for key, value in body.items():
        current = cached.get(key)
        if key == ITEMS_FIELD and isinstance(value, list) and isinstance(current, list):
            cached[key] = _fold_items(current, value)
        elif key == OPTIONS_FIELD and isinstance(value, list) and isinstance(current, list):
            cached[key] = _fold_options(current, value)
        else:
            cached[key] = value


def _changes_nothing(rep: dict, body: dict) -> bool:
    folded = copy.deepcopy(rep)
    _fold_write_into(folded, body)
    return folded == rep


def _fold_options(cached: list, written: list) -> list:
    """Apply a one-token `options` write without dropping the other tokens.

    The same truncation `_fold_items` exists for, in the other list shape this
    firmware uses. `/mode/vs/0`'s options is a flat array of `Token_Value` strings
    — 25 to 26 of them on the air conditioners here — and a write carries **only
    the token being changed**, `["Light_Off"]`. A plain assignment therefore
    replaces twenty-odd tokens with one, and every capability gated on a token's
    presence reads as absent until the next poll: the appliance has not changed,
    but the app has forgotten what it advertises.

    Tokens are matched on the prefix before the first underscore, which is how
    they are read back (`_option_token`). A prefix that is not already present is
    appended rather than dropped, so a board advertising a token only after it is
    first set does not lose it.
    """
    def prefix(token):
        return token.split("_", 1)[0] if isinstance(token, str) else None

    merged = list(cached)
    for token in written:
        key = prefix(token)
        if key is None:
            continue
        for index, existing in enumerate(merged):
            if prefix(existing) == key:
                merged[index] = token
                break
        else:
            merged.append(token)
    return merged


def _fold_items(cached: list, written: list) -> list:
    merged = [dict(item) if isinstance(item, dict) else item for item in cached]
    for patch in written:
        if not isinstance(patch, dict):
            continue
        target = next(
            (item for item in merged
             if isinstance(item, dict) and item.get(ITEM_ID) == patch.get(ITEM_ID)),
            None,
        )
        if target is None:
            merged.append(dict(patch))
        else:
            target.update(patch)
    return merged


class ApplianceDevice(device.Device):

    # None on every appliance that takes the certificate, which then never touches any
    # of what follows from it.
    _owner_key: OwnerKey | None = None
    _read_mode: str | None = None
    _ephemeral_port = False
    # The driver this device belongs to, and so the types it may turn out to be.
    DRIVER_ID = "appliance"
    _NOT_KEPT = "error.not_kept"
    # Set on one that connects only when messages are kept short. See `probe.probe`.
    _fragmented = False
    # (capability, value) that Homey would not take, each logged once.
    _refused: frozenset = frozenset()

    def _read_store(self) -> None:
        """Where this appliance is and how it has to be reached."""
        store = self.get_store()
        self._host = store.get(STORE_HOST)
        self._port = int(store.get(STORE_PORT))
        self._serial = str(store.get(STORE_SERIAL) or "")
        self._owner_key = OwnerKey.from_store(store)
        self._read_mode = store.get(STORE_READ_MODE) or None
        self._ephemeral_port = bool(store.get(STORE_EPHEMERAL_PORT))
        self._fragmented = bool(store.get(STORE_FRAGMENTED))

    async def on_init(self) -> None:
        self._read_store()
        self._failures = 0
        self._registry = None
        self._resources: dict = {}
        # /oic/d's `rt`. Read once per session rather than per poll: it is a
        # static declaration of what the appliance is, and it costs a GET the
        # batch response cannot fold in.
        self._device_types: tuple = ()
        # Resolved once at start: messages are raised from the poll loop and from
        # capability listeners, where awaiting a settings read on every failure would
        # be wasteful and would run during the failure it is describing.
        self._language = await compat.ui_language(self.homey)
        self._poll_task = None
        # Retained so the event loop keeps a strong reference: a task held only by
        # the loop's transient set can be garbage-collected mid-flight, which would
        # silently drop a pushed update.
        self._tasks: set = set()
        self._door_timer = None
        self._door_updates = {}
        self._door_task = None
        self._door_read_failed = False

        # Push state. Starts in poll mode; observe is entered only once enough
        # initial notifications have actually arrived.
        self._observing = False
        self._notified: set = set()
        self._observe_hrefs: set = set()
        self._observe_attempted_at = 0.0
        self._subscribed_at = 0.0
        self._observe_pending = False
        self._observe_failed = 0
        # Consecutive attempts that produced no notification at all. Widens the
        # retry interval, so a device whose push channel is simply dead is not
        # re-subscribed every ten minutes forever.
        self._observe_silent_rounds = 0
        self._last_notify_at = 0.0
        # href -> monotonic deadline. A just-written resource ignores incoming
        # notifications briefly, so a slow-settling device can't revert the value
        # that was just set.
        self._settling: dict = {}
        # href -> monotonic time it is due to be read again. See `_reread_later`.
        self._rereads: dict = {}

        # The certificate lives at app level, not in the device store, so
        # rotating it repairs every paired appliance at once instead of needing
        # each one re-paired.
        self._session = self._make_session(
            await compat.setting_get(self.homey, SETTING_LEAF_CERT),
            await compat.setting_get(self.homey, SETTING_LEAF_KEY),
        )

        for capability in self.get_capabilities():
            self.register_capability_listener(
                capability, self._make_listener(capability)
            )

        # Previous values, so flow triggers fire on a transition rather than on every
        # poll that happens to see the same state.
        self._previous: dict = {}
        # capability -> the options last handed to Homey, so re-pushing an unchanged
        # set every poll can be skipped.
        self._applied_options: dict = {}

        self.log(f"{self.get_name()} init ({self._host}:{self._port})")
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def on_uninit(self) -> None:
        self._door_updates = None  # Discard any GET result still in flight.
        if self._door_timer is not None:
            self._door_timer.cancel()
            self._door_timer = None
        if self._poll_task is not None:
            self._poll_task.cancel()
        # A write still in flight can ask for a read after this, and a read would open
        # the session again. A door read already holding the session finishes first: cut
        # off while connecting, it would leave that connection open.
        self._session.retired = True
        for task in list(self._tasks):
            if task is not self._door_task:
                task.cancel()
        await self._session.close()

    def _make_session(self, cert_pem, key_pem) -> Session:
        extra = {} if self._owner_key is None else {
            "owner_key": self._owner_key,
            "read_mode": self._read_mode,
            "ephemeral_port": self._ephemeral_port,
        }
        if self._fragmented:
            extra["fragmented"] = True
        return Session(self._host, self._port, cert_pem, key_pem, log=self.log,
                       on_notification=self._on_notification, **extra)

    async def _probe_args(self) -> tuple | None:
        """What `probe.probe` needs after the host, or None with no way to connect."""
        cert_pem = await compat.setting_get(self.homey, SETTING_LEAF_CERT)
        key_pem = await compat.setting_get(self.homey, SETTING_LEAF_KEY)
        if self._owner_key is not None:
            return cert_pem, key_pem, self._owner_key
        return (cert_pem, key_pem) if cert_pem and key_pem else None

    # --- polling ----------------------------------------------------------

    def silent_hrefs(self) -> set:
        """Subscribed resources that have never sent a notification.

        One definition, used by the poll cadence below and by the diagnostics
        report. It was written out twice before — the alarm reader had just been
        bitten by exactly that, two copies of one rule drifting apart — so this is
        the method both call.
        """
        return (self._observe_hrefs or set()) - (self._notified or set())

    def _poll_interval(self) -> float:
        # Push mode slows polling to a summary sweep, and that is only safe for
        # resources that actually push. A resource can be subscribed and never
        # notify: this app enters push mode on a quorum, so up to a fifth of the
        # subscribed set can be silent while the verdict still passes.
        #
        # Those readings were then refreshed only by the sweep — up to 300 s stale,
        # on values like power and the setpoint. Upstream hit the same thing
        # (issue #92) with a 30 s window; ours is ten times worse because the sweep
        # is that much slower.
        #
        # Staying on the normal interval is the cheap fix rather than sub-polling
        # each silent href: a poll here reads `/device/0` as one batch, so refreshing
        # everything costs one GET while N per-href GETs would cost N. Push still
        # earns its keep on a device whose channel is complete — the interval only
        # stays fast while something is actually missing.
        if self._observing and not self.silent_hrefs():
            return OBSERVE_SWEEP_INTERVAL_S
        try:
            return float(self.get_settings().get("poll_interval") or POLL_INTERVAL_S)
        except (TypeError, ValueError):
            return POLL_INTERVAL_S

    # --- push -------------------------------------------------------------

    def _observable_hrefs(self) -> list:
        """The distinct resources any bound capability reads from.

        Subscribing to exactly these keeps the subscription count proportional to
        what the device actually drives, rather than observing resources nothing
        reads.
        """
        own = set(self.get_capabilities())
        hrefs = {
            spec.href for spec in self._registry.specs
            if spec.capability in own and spec.href in self._resources
        }
        # The door contact is read from every door resource at once. `/device/0` brings
        # them all; read one by one, a door left out would stay open in the cache.
        if self._owner_key is not None and "alarm_contact" in own:
            hrefs |= {href for href in self._resources if is_door(href)}
        if fridge_doors.matches(self._resources):
            hrefs.discard(fridge_doors.AGGREGATE)
            hrefs.update(fridge_doors.SOURCES)
        return sorted(hrefs)

    async def _try_observe(self) -> None:
        """Subscribe, then let a later poll judge whether push actually works.

The judgment is deliberately not made here. The initial notifications keep
        arriving after the subscribes are sent, so deciding from inside a fixed sleep
        reaches a verdict before the evidence is in. That is what made a device with
        21 of 22 resources notifying get recorded as push-unavailable.

        The subscribes themselves take about six seconds: since 0.1.32 at the latest the
        library sends no more than five a second. It did not in 0.1.1.
        """
        if self._fragmented:
            return      # a longer notification would never arrive, and end the session
        now = time.monotonic()
        if self._observe_pending:
            return
        if self._observing:
            if now - self._subscribed_at < OBSERVE_REFRESH_S:
                return
        elif (self._observe_attempted_at
              and now - self._observe_attempted_at < self._observe_retry_after()):
            return

        hrefs = self._observable_hrefs()
        if not hrefs:
            return

        self._observe_attempted_at = now
        self._notified.clear()
        self._observe_hrefs = set(hrefs)
        failed = 0
        for index, href in enumerate(hrefs):
            if index:
                # Spaced, because the appliance drops the initial notifications when
                # the registrations arrive back to back — see
                # OBSERVE_SUBSCRIBE_SPACING_S. `asyncio.sleep`, not the library's
                # `time.sleep`: this must not hold an executor thread, since all nine
                # appliances subscribe at once when the app starts.
                await asyncio.sleep(OBSERVE_SUBSCRIBE_SPACING_S)
            try:
                await self._session.subscribe(href.strip("/").split("/"))
            except Exception as exc:
                failed += 1
                self.log(f"subscribe {href} failed: {exc}")
        self._subscribed_at = time.monotonic()
        self._observe_pending = True
        self._observe_failed = failed
        self.log(f"subscribed to {len(hrefs) - failed}/{len(hrefs)} resources")

    async def _drop_to_polling(self) -> None:
        """Stop claiming push, and make the settings say so.

        Deliberately does not touch `_observe_silent_rounds` or
        `_observe_attempted_at`: the backoff those drive is about a channel that
        subscribes and then stays quiet, which is a different fault from a device
        that cannot be reached at all. Widening the retry window because the
        appliance was unplugged would leave it polling long after it came back.
        """
        if not (self._observing or self._observe_pending):
            return
        self._observing = False
        self._observe_pending = False
        await self._sync_settings()

    def _observe_retry_after(self) -> float:
        """How long to wait before subscribing again after giving up.

        A device that answers *some* notifications is worth retrying on the normal
        cadence — the channel works and only fell under the threshold. One that
answers none is a different case, and the living-room air conditioner here
        is it: 27 resources subscribed, not one notification, ever. Retrying that
        every ten minutes costs 27 CON subscribes each time and leaves another 27
        observer registrations on an appliance the library already warns remembers
        them across sessions. Left alone that is roughly 3,900 pointless requests a
        day.

        The cost used to be described as "over five seconds of exclusive session time
        while polls queue behind it". That was wrong — `Session.subscribe` takes the
        lock per href, so nothing queues for seconds. The waste is the requests and the
        registrations, not a held lock.

        So silence doubles the wait, up to the refresh interval. Any notification
        at all resets it, as does a rebuilt session.
        """
        if not self._observe_silent_rounds:
            return OBSERVE_RETRY_S
        widened = OBSERVE_RETRY_S * (2 ** min(self._observe_silent_rounds, 8))
        return min(widened, OBSERVE_REFRESH_S)

    def _evaluate_observe(self) -> None:
        """Decide push vs poll once the grace period has actually elapsed."""
        if not self._observe_pending:
            return
        if time.monotonic() - self._subscribed_at < OBSERVE_GRACE_S:
            return

        hrefs = self._observe_hrefs
        got = len(self._notified & hrefs)
        # `got` counts two things at once, and comparing it across devices without
        # allowing for that has been wrong twice. A registration's response *is* its
        # first notification — two switched-off units read 27/27 shortly after an
        # install, which nothing else explains — so on a healthy channel a quorum is
        # a fair test. But `_notified` is only cleared at re-subscribe, so it also
        # accumulates real changes: an idle unit went 0 -> 7 in 70s when switched on,
        # with `_observe_silent_rounds` and the retry window untouched.
        #
        # So two devices' counts mean the same thing only at the same offset from
        # their last re-subscribe. Both earlier attempts to tune this ignored that:
        # requiring one notification, then restoring 0.8 on the strength of four
        # switched-off units reading 27, 26, 3 and 6 of 27 — a spread that is about
        # where each sat in a six-hour cycle, not about the channel.
        #
        # Left alone deliberately, and the threshold is not what is worth fixing:
        # delivery of the initial notifications is variable enough that no single
        # round decides anything. One switched-off unit, sampled at the same offset
        # after four app starts, read 27/27, 27/27, 27/27 and 8/27 — so this verdict
        # can flip with nothing having changed. Failing it costs polling, never
        # correctness. docs/BACKLOG.md has the rounds and the miss-detection metric
        # that would judge push without depending on registration-time delivery.
        needed = max(1, int(len(hrefs) * OBSERVE_SUCCESS_FRACTION))
        self._observe_pending = False

        if got >= needed:
            if not self._observing:
                self._observing = True
                self.log(
                    f"push mode: {got}/{len(hrefs)} resources notified; "
                    f"summary sweep every {OBSERVE_SWEEP_INTERVAL_S:.0f}s"
                )
        else:
            if self._observing:
                self.log(f"push lost ({got}/{len(hrefs)} notified); back to polling")
            else:
                self.log(
                    f"push unavailable ({got}/{len(hrefs)} notified, "
                    f"{self._observe_failed} subscribe errors); polling, "
                    f"next attempt in {self._observe_retry_after():.0f}s"
                )
            self._observing = False

        # Keyed on the verdict, not on "anything at all". `if got:` was truthy for a
        # round that delivered 3 of 27, so the backoff reset every time and the retry
        # stayed at OBSERVE_RETRY_S forever — which is the re-subscribe churn that
        # was mistakenly attributed to the threshold and then fixed at the wrong end.
        # A round that misses the quorum is not evidence the channel works.
        if got >= needed:
            self._observe_silent_rounds = 0
        else:
            self._observe_silent_rounds += 1

    def _on_notification(self, href: str, rep: dict) -> None:
        """A pushed resource update. Called on the event loop by Session."""
        self._notified.add(href)
        self._last_notify_at = time.monotonic()
        deadline = self._settling.get(href)
        if deadline and time.monotonic() < deadline:
            # Mid-settle after a write: the device may still be reporting the old
            # value, which would undo the optimistic one. It may also be reporting a
            # real change, and nothing would repeat that before the next poll.
            cached = self._resources.get(href) or {}
            if {**cached, **rep} != cached:
                self._reread_later(href, deadline)
            return
        if href in self._rereads:
            # Newer than a reading already on its way, so that one is taken again.
            self._reread_later(href, time.monotonic())
        if href in fridge_doors.SOURCES and fridge_doors.matches(self._resources):
            state = fridge_doors.open_state(rep)
            if state is None or self._door_updates is None:
                return
            # Stage separately so a partial door update cannot leak into the cache.
            self._door_updates[href] = state
            if self._door_timer is not None:
                self._door_timer.cancel()
            self._door_timer = asyncio.get_running_loop().call_later(
                fridge_doors.DEBOUNCE_S, self._flush_doors)
            return
        if _replaces_on_notify(href):
            self._resources[href] = dict(rep)
        else:
            merged = self._resources.setdefault(href, {})
            merged.update(rep)
        self._start_apply(href)

    def _flush_doors(self) -> None:
        self._door_timer = None
        if self._door_task is None and self._door_updates:
            self._door_task = self._track_task(self._publish_doors())

    async def _publish_doors(self) -> None:
        try:
            if not self._door_updates or self._door_timer is not None:
                return  # Shutdown or a new notification landed before the task ran.
            updates, self._door_updates = self._door_updates, {}
            both = updates.keys() == fridge_doors.SOURCES
            if both and self._door_read_failed:
                # That read reconnected, and a new session reports both doors again.
                # Reading after each of those would go round for as long as it fails.
                states, self._door_read_failed = updates, False
            else:
                states = await self._read_doors()
                self._door_read_failed = states is None
                if states is None and both:
                    states = updates
            if (self._door_updates is None or self._door_updates
                    or not fridge_doors.matches(self._resources)):
                return  # Stopped, superseded by newer push, or surface changed.
            # With neither a read nor both notifications, a poll that came in
            # meanwhile was held back and is shown now.
            for href, state in (states or {}).items():
                self._resources[href]["openState"] = state
            await self._apply_href(fridge_doors.COOLER)
        except Exception as exc:
            self.log(f"applying door states failed: {exc}")
        finally:
            self._door_task = None
            if self._door_timer is None and self._door_updates:
                self._flush_doors()

    async def _read_doors(self) -> dict | None:
        """Both raw states as they are now, or None if this read did not give them.

        Read even when both doors were heard from: a fridge opened and shut within the
        quiet period sends four notifications, and with the last one lost the two that
        are kept belong to different moments.
        """
        try:
            states = fridge_doors.aggregate_states(await self._session.read_resource(
                fridge_doors.AGGREGATE.strip("/").split("/")))
        except Exception as exc:
            self.log(f"door verification failed: {exc}")
            return None
        if states is None:
            self.log("door verification GET did not return both raw states")
        return states

    def _track_task(self, coroutine):
        # A callback, not a coroutine the loop awaits — so the task is kept in a set
        # and discarded on completion rather than left unreferenced.
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _start_apply(self, href: str) -> None:
        self._track_task(self._apply_href(href))

    def _reread_later(self, href: str, due: float) -> None:
        """Read one resource again at `due`, or once it has settled if that is later.

        For what a push cannot be relied on to say: a notification ignored because it
        came right after a write, and a resource the appliance changes by itself when
        another is written.
        """
        waiting = href in self._rereads
        self._rereads[href] = max(due, self._rereads.get(href, due))
        if waiting:
            return
        task = asyncio.create_task(self._reread(href))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _reread(self, href: str) -> None:
        tried = False
        try:
            while True:
                due = max(self._rereads[href], self._settling.get(href, 0.0))
                if (wait := due - time.monotonic()) > 0:
                    await asyncio.sleep(wait)
                    continue
                # Briefly, and letting go in between: the user may be waiting to send
                # something on the session this would otherwise hold for 10 s.
                try:
                    rep = await self._session.read_resource(
                        href.strip("/").split("/"), first_wait=URGENT_WAIT_S)
                except (ConnectionError, TimeoutError):
                    if tried:
                        raise
                    tried = True
                    continue
                # Written or asked for again while this was being read: what came back
                # may be from before, so look once more.
                if max(self._rereads[href], self._settling.get(href, 0.0)) <= due:
                    break
        except Exception as exc:
            self.log(f"reading {href} again failed: {exc}")
            return
        finally:
            self._rereads.pop(href, None)
        if rep:
            self._resources[href] = rep
            await self._apply_href(href)

    async def _apply_href(self, href: str) -> None:
        if self._registry is None:
            return
        hrefs = {href}
        if is_door(href):
            # The door contact is bound to one door resource and read from all of them.
            # Left to its own resource, it would keep a door open that closed after it.
            spec = self._registry.spec_for("alarm_contact", self._resources)
            hrefs |= {spec.href} if spec else set()
        try:
            # Before the value: Homey need not take one that is not in its list yet.
            await self._sync_capability_options(lists_only=True)
            for each in sorted(hrefs):
                await self._apply(self._resources, only_href=each)
        except Exception as exc:
            self.log(f"applying pushed update for {href} failed: {exc}")

    async def _poll_loop(self) -> None:
        # Back off on repeated failure rather than hammering a device that is
        # unplugged or asleep; the appliance firmware drops requests when hit faster
        # than its ceiling. The counter lives on the instance because relocation
        # reads it too.
        while True:
            try:
                await self._poll_once()
                self._failures = 0
                self._relocate_wait, self._relocate_after = RELOCATE_AGAIN_S, None
                delay = self._poll_interval()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._failures += 1
                if self._failures == 1:
                    self._lost_at = time.monotonic()
                delay = min(self._poll_interval() * min(self._failures, 6), 300)
                self.log(
                    f"poll failed ({self._failures}): {exc}; retrying in {delay:.0f}s"
                )
                # A failed poll never reaches `_evaluate_observe` or
                # `_sync_settings`, so an appliance that drops off the network — off
                # at the breaker, Wi-Fi down — used to keep claiming push for as long
                # as it stayed away: the advanced settings read "push, 27
                # subscriptions" and the `is_pushing` Flow condition stayed true,
                # hours after the session it counted had gone. Nothing can be
                # arriving by push down a channel whose reads are failing, so say so.
                # No resubscribe is attempted here; there is no live session to
                # register on, and `_try_observe` picks it up once polling recovers.
                await self._drop_to_polling()
                # Only a persistent failure reaches the user. The first few are
                # retried quietly: a restarted app leaves the appliance holding an
                # orphaned DTLS association and the first handshake into it is
                # refused, which the app recovers from on its own. Reporting that
                # put protocol internals on a tile for something self-healing.
                if self._failures >= UNAVAILABLE_AFTER_FAILURES:
                    await self.set_unavailable(self._unavailable_reason(exc))
                # Asked on every failure, unlike the search below, which costs far more:
                # the port moves with a power cycle, so an appliance that comes back
                # after a day unplugged is on a new one long after the third failure.
                try:
                    if await self._follow_moved_port():
                        delay = 1.0
                        self._failures = 0
                        await asyncio.sleep(delay)
                        continue
                except Exception as move_error:
                    self.log(f"looking for a moved port failed: {move_error}")
                # Repeated failure is what a DHCP move looks like from here, so
                # search for the appliance by serial before settling into backoff, and
                # again now and then for as long as it stays away.
                if self._failures >= RELOCATE_AFTER_FAILURES:
                    try:
                        if await self._relocate_if_due():
                            delay = 1.0
                            self._failures = 0
                        elif self._relocate_after is None:
                            # Another device is searching. Its turn comes soon.
                            delay = min(delay, self._poll_interval())
                    except Exception as relocate_error:
                        self.log(f"relocation failed: {relocate_error}")
            await asyncio.sleep(delay)

    def _unavailable_reason(self, exc: Exception) -> str:
        """What to tell the user when the appliance stays unreachable.

        Never `str(exc)`. That is where "DTLS handshake error (SSL routines, tlsv1
        alert decode error)" came from — accurate, and no help to someone looking at
        a greyed-out tile. The two causes a user can act on are told apart: an
        appliance that will not complete a handshake, and one that is not answering
        at all.
        """
        return self.known_cause(exc) or i18n.translate("error.unreachable", self._language,
                              host=str(self._host))

    def known_cause(self, exc: Exception) -> str | None:
        """What to tell the user when `exc` says more than that nothing answered."""
        if self._owner_key is not None and probe.refuses_owner_key(exc):
            return i18n.translate("error.owner_key_refused", self._language,
                                  host=str(self._host))
        if probe.refused_handshake(exc):
            return i18n.translate("error.handshake_refused", self._language)
        return None

    def _identity_is_verifiable(self) -> bool:
        """Whether the stored serial can actually prove identity.

        read_serial falls back to "host:port" for firmware that reports a
        placeholder serial, and that fallback stops being meaningful the moment the
        address changes — so those devices are relocated but not identity-checked.
        """
        return bool(self._serial) and ":" not in self._serial

    async def refresh_now(self) -> None:
        """Re-read the appliance and apply what it reports, without waiting for the
        next poll.

        For a Flow card that applies several settings in sequence: each step has to
        decide from what the appliance holds *now*, not from a cache that is up to
        OBSERVE_SWEEP_INTERVAL_S old once the device is on push. Raises what the
        poll would have raised, so a card fails rather than acting on nothing.

        Deliberately not `_poll_once`: that also advances the push lifecycle, which a
        Flow card has no business doing. See `_poll_once`.
        """
        await self._read_and_apply()

    async def check_now(self) -> dict:
        """Read `/device/0` over this device's own session, for Repair to test with.

        Deliberately not a fresh `probe.probe` at the stored address. This app pins
        one UDP source port per appliance so that a reconnect reuses the same
        5-tuple and the appliance evicts any orphaned association (RFC 6347 §4.2.8)
        — which is exactly what a second session to the same address would trigger
        against the *live* one. Testing a healthy device would then destroy its
        subscriptions, and nothing would tell it: `_observing` stays True, so
        `_try_observe` does not resubscribe until OBSERVE_REFRESH_S (six hours) has
        passed, leaving it silently degraded to the five-minute sweep.

        Using the live session also tests the path the device actually uses, and it
        reconnects on its own if the session had dropped.
        """
        resources = await self._session.read_device0()
        return {
            "host": self._host,
            "port": self._port,
            "serial": read_serial(resources, self._host, self._port),
        }

    async def move_to(self, host: str, port: int) -> None:
        """Point this device at a new address, taking the live session with it.

        The single entry point for relocation, called both by the automatic sweep
        below and by Repair in the driver. Repair used to write only the store,
        which looks equivalent and is not: nothing re-reads the store. There is no
        store-change hook in the SDK — `on_init` reads it once — so the running
        device kept its old address, kept polling it, and kept showing it in the
        advanced settings, while Repair reported success. The change took effect
        only on the next app restart.

        Every step here matters. The old session is closed first so its socket and
        the appliance's association go away rather than lingering — this app pins a
        source port per device, so a session left open holds the port the new one
        needs. The observe flags are cleared because the subscriptions belonged to
        the session that just closed.
        """
        credentials = await self._probe_args()
        if credentials is None:
            raise RuntimeError(i18n.translate("error.no_credentials", self._language))

        self._session.retired = True
        with contextlib.suppress(Exception):
            await self._session.close()
        await self._remember_location(host, port)
        self._session = self._make_session(*credentials[:2])
        self._observing = False
        self._observe_pending = False
        self._observe_attempted_at = 0.0
        # A new session is a new channel: whatever was wrong with the old one is
        # not evidence about this one.
        self._observe_silent_rounds = 0
        await self._sync_settings()

    async def probe_here(self, *args, **keywords) -> dict:
        """`probe.probe` at this device's own address, which needs its source port."""
        connected = self._session.connected
        try:
            return await self._session.while_closed(
                functools.partial(self.probe_call, *args, **keywords))
        except Exception:
            # Nothing is pushed until it is open again, and the next poll can be five
            # minutes off.
            if connected:
                with contextlib.suppress(Exception):
                    await self._session.connect()
            raise

    def probe_call(self, *args, **keywords) -> dict:
        """`probe.probe`, connecting the way this appliance is known to need. Blocking.

        Unless the caller says to find out again, with `fragmented=None`.
        """
        if self._fragmented:
            keywords.setdefault("fragmented", True)
        return probe.probe(*args, **keywords)

    async def adopt_access(self, result: dict) -> None:
        """Take over how a probe had to connect and read, ahead of `move_to`.

        With the certificate that is only whether messages had to be kept short.
        """
        if self._owner_key is None:
            fragmented = bool(result.get("fragmented"))
            if fragmented == self._fragmented:
                return
            self._fragmented = fragmented
            access = {STORE_FRAGMENTED: fragmented}
        else:
            access = self._access(result)
            self._read_mode = access[STORE_READ_MODE]
            self._ephemeral_port = access[STORE_EPHEMERAL_PORT]
        try:
            await self._store(access)
        except Exception as exc:
            # As with the address below: it works until the restart, and Repair then.
            self.log(f"storing how this appliance is read failed: {exc}")

    @staticmethod
    def _access(result: dict) -> dict:
        return {STORE_READ_MODE: result.get("read_mode"),
                STORE_EPHEMERAL_PORT: bool(result.get("ephemeral_source_port"))}

    async def _store(self, values: dict) -> None:
        """Persist all of `values` or put back what was there, and raise."""
        before = dict(self.get_store() or {})
        try:
            for key, value in values.items():
                await self._store_one(key, value)
        except Exception:
            for key in values:
                with contextlib.suppress(Exception):
                    await self._store_one(key, before.get(key))
            raise

    async def _store_one(self, key: str, value) -> None:
        result = self.set_store_value(key, value)
        if hasattr(result, "__await__"):
            await result

    async def use_owner_key(self, owner_key: OwnerKey, host: str,
                            report=lambda **_: None, confirm=lambda: None) -> dict:
        """Connect with a key the user entered in Repair, and keep it if it works.

        Nothing changes unless the appliance answered over it and is still this one, so
        a mistyped key leaves a working device alone. `confirm` is called before the
        first change and may raise to prevent it.
        """
        result = await self._session.while_closed(
            probe.probe, host, "", "", owner_key, report)
        confirm()
        found = str(result["serial"])
        if self._identity_is_verifiable() and found != self._serial:
            raise ValueError(i18n.translate(
                "error.wrong_device", self._language,
                host=host, expected=self._serial, found=found))
        try:
            await self._store({
                **owner_key.to_store(), **self._access(result),
                **({STORE_FRAGMENTED: False} if self._fragmented else {})})
        except Exception as exc:
            # The type alone: Homey's message could quote what it was given.
            self.log(f"storing the owner key failed: {type(exc).__name__}")
            raise ValueError(i18n.translate(
                "error.owner_key_not_saved", self._language)) from None
        self._owner_key = owner_key
        self._read_mode = result.get("read_mode")
        self._ephemeral_port = bool(result.get("ephemeral_source_port"))
        self._fragmented = False
        await self.move_to(host, result["port"])
        return result

    async def _remember_location(self, host: str, port: int) -> None:
        """Persist a new address and reflect it in the settings the user sees."""
        self._host, self._port = host, port
        for setter, args in (
            ("set_store_value", (STORE_HOST, host)),
            ("set_store_value", (STORE_PORT, port)),
        ):
            method = getattr(self, setter, None)
            if callable(method):
                try:
                    result = method(*args)
                    if hasattr(result, "__await__"):
                        await result
                except Exception as exc:
                    self.log(f"storing {args[0]} failed: {exc}")

    async def _sync_settings(self) -> None:
        """Keep the advanced settings showing what is actually in use.

        They were previously written only at pairing, so after an address change the
        panel would keep showing the old one — the value a user goes there to check.
        """
        mode = "push" if self._observing else "polling"
        detail = f"{mode}, {self._session.subscription_count} subscriptions" \
            if self._observing else mode
        wanted = {
            "host": str(self._host),
            "port": str(self._port),
            "serial": self._serial,
            "status": detail,
        }
        try:
            current = self.get_settings() or {}
        except Exception:
            current = {}
        changed = {k: v for k, v in wanted.items() if str(current.get(k, "")) != v}
        if not changed:
            return
        try:
            result = self.set_settings(changed)
            if hasattr(result, "__await__"):
                await result
        except Exception as exc:
            self.log(f"updating settings failed: {exc}")

    # (host, advertised ports) last found to belong to some other appliance.
    _not_ours = None

    async def _follow_moved_port(self) -> bool:
        """Re-point at this address's new secure port, if it advertises one.

        The port is assigned by the appliance's kernel at boot. Inside the fixed range
        it is stable enough to have gone unnoticed; outside it the stored port goes
        stale at the first power cut (issue #14). Costs two small datagrams when
        nothing has moved, and the serial still has to match before anything changes:
        the address may have been handed to a different appliance meanwhile. An
        appliance with an owner key may report no usable serial and is followed anyway:
        no other one completes a handshake with its key.
        """
        if not self._identity_is_verifiable() and self._owner_key is None:
            return False
        loop = asyncio.get_running_loop()
        moved = await loop.run_in_executor(None, probe.moved_ports, self._host, self._port)
        # Another appliance has this address and was asked already. Asking again would
        # knock its own session over on every failed poll, since the source port is
        # chosen by host and a paired neighbour is using it.
        if not moved:
            self._not_ours = None       # whoever it was has gone
            return False
        if (self._host, moved) == self._not_ours:
            return False
        credentials = await self._probe_args()
        if credentials is None:
            return False
        self.log(f"{self._host} now advertises {moved} instead of {self._port}")
        host = self._host
        async with discovery.turn(host):
            if self._host != host:
                return True             # Repair was quicker
            # The probe binds the source port this session is pinned to.
            await self._session.close()
            result = await loop.run_in_executor(
                None, self.probe_call, self._host, *credentials)
        if self._identity_is_verifiable() and str(result["serial"]) != self._serial:
            self.log(f"{self._host} is a different appliance now; not following it")
            self._not_ours = (self._host, moved)
            return False
        await self.adopt_access(result)
        await self.move_to(self._host, result["port"])
        return True

    # When polls began to fail, and when this appliance last answered to its serial.
    _lost_at = 0.0
    _confirmed_at = 0.0
    # When the next search may begin, None before the first one since it last answered,
    # and how long to wait after that one.
    _relocate_after: float | None = None
    _relocate_wait = RELOCATE_AGAIN_S

    async def _relocate_if_due(self) -> bool:
        """Search for this appliance, unless it was done lately or another device is at it.

        Appliances that were moved together are lost together. One that finds another
        searching comes back at its next failed poll, rather than keep its own polls
        waiting for a search that can take minutes.
        """
        searching = _SEARCHING.setdefault(asyncio.get_running_loop(), asyncio.Lock())
        if searching.locked() or (
                self._relocate_after is not None and time.monotonic() < self._relocate_after):
            return False
        async with searching:
            try:
                return await self._relocate()
            finally:
                self._relocate_after = time.monotonic() + self._relocate_wait
                self._relocate_wait = min(2 * self._relocate_wait, RELOCATE_AGAIN_MAX_S)

    def _settled_hosts(self) -> set:
        """Addresses where another paired appliance has proved to be since this one was lost.

        A probe there would take the source port of its live session, at every search.
        One that is failing itself is not counted: the two may have swapped addresses. Nor
        is one without a usable serial, which could not tell if it were talking to this
        one, nor one whose proof is old: a TV that went dark counts as polled.
        """
        since = max(self._lost_at, time.monotonic() - 2 * OBSERVE_SWEEP_INTERVAL_S)
        devices = []
        for driver_id in DRIVERS:
            with contextlib.suppress(Exception):
                devices += self.homey.drivers.get_driver(driver_id).get_devices()
        return {
            other._host for other in devices
            if isinstance(other, ApplianceDevice) and other is not self
            and getattr(other, "_failures", 1) == 0 and other._confirmed_at > since}

    async def _relocate(self) -> bool:
        """Find this appliance again after its address changed.

        Identity is the serial, not the address, so a DHCP move is recoverable
        without re-pairing. Sweeping is cheap; the handshake per candidate is not, and it
        disturbs whoever is connected there, so addresses known to be another appliance's
        are left out. Being wrong about that costs time until the next search, whereas
        skipping the serial check would risk binding to the wrong appliance.
        """
        credentials = await self._probe_args()
        if credentials is None:
            return False
        if not self._identity_is_verifiable():
            self.log("cannot relocate: this appliance reports no usable serial")
            return False

        lost = self._host
        self.log(f"looking for {self._serial} after losing {lost}")
        try:
            candidates = await discovery.sweep_for(lost)
        except Exception as exc:
            self.log(f"relocation sweep failed: {exc}")
            return False

        loop = asyncio.get_running_loop()
        for host, _port in candidates:
            if host == lost or host in self._settled_hosts():
                continue
            async with discovery.turn(host):
                if self._host != lost:
                    return True         # Repair was quicker
                try:
                    result = await loop.run_in_executor(
                        None, self.probe_call, host, *credentials
                    )
                except Exception:
                    continue
            if str(result["serial"]) != self._serial:
                continue
            if self._host != lost:
                return True
            self.log(f"found at {host}:{result['port']}; updating")
            await self.adopt_access(result)
            await self.move_to(host, result["port"])
            return True

        if self._host != lost:
            return True
        self.log(f"{self._serial} not found on the network")
        return False

    async def _poll_once(self) -> None:
        """One scheduled poll: read the appliance, then advance the push lifecycle."""
        await self._read_and_apply()
        # The lifecycle belongs to the poll loop and to nothing else. It used to sit
        # in the same method the Flow card calls through `refresh_now`, so applying a
        # setting could fire a 27-resource subscribe round and flip the device between
        # push and polling **in the middle of the card** — `_try_observe` is only
        # time-gated, so it fires mid-card exactly when the retry window has elapsed,
        # which is the state a device with a struggling channel lives in.
        self._evaluate_observe()
        await self._try_observe()
        await self._sync_settings()

    async def _read_and_apply(self) -> None:
        """Read `/device/0` and push every value into its capability.

        Shared by the poll loop and by `refresh_now`, rather than duplicated, so the
        two cannot drift apart — drift is how the observe lifecycle ended up running
        inside a Flow card in the first place.

        `_sync_capabilities` stays here deliberately. Leaving it to the poll loop
        would mean a card could ask to write a capability the device has not been
        given yet and raise, and it is the same call that let an already-paired range
        hood pick up a corrected mapping without being deleted and re-added. It
        compares before acting, so a card run costs a comparison.
        """
        if (self._owner_key is None
                and not await compat.setting_get(self.homey, SETTING_LEAF_CERT)):
            # Distinct from a network failure, and fixable in one place, so say
            # where rather than reporting a bare connection error.
            raise RuntimeError(i18n.translate("error.no_credentials", self._language))
        self._resources = await self._session.read_device0()

        # Confirm this is still the appliance we were paired with. Two devices
        # swapping addresses over DHCP would otherwise leave each one silently
        # driving the other — worse than being unavailable.
        if self._identity_is_verifiable():
            seen = read_serial(self._resources, self._host, self._port)
            if seen != self._serial:
                self._resources = {}
                raise RuntimeError(i18n.translate(
                    "error.wrong_device", self._language,
                    host=self._host, expected=self._serial, found=seen))
            self._confirmed_at = time.monotonic()

        if self._registry is None:
            self._device_types = await self._read_device_types()
            found = registry.resolve(self._resources, self._device_types)
            self._registry = found if found and found.driver == self.DRIVER_ID else None
            if self._registry is None:
                raise RuntimeError(i18n.translate("error.not_recognised", self._language))
            unbound = registry.unbound_hrefs(self._resources, self._registry)
            self.log(
                f"registry {self._registry.name}, "
                f"oic.d {list(self._device_types) or 'absent'}, "
                f"{len(unbound)} unbound resources: {unbound}"
            )
            await self._sync_device_class()
        # Outside the block above on purpose: the resource surface changes while the
        # app is running, not only between versions. A convertible refrigerator
        # switched from fridge to freezer moves its setpoint to the other
        # compartment; a cooktop's Bluetooth probe appears when it is paired. Both
        # were invisible until the next app restart when this ran once per start.
        # Both calls compare before acting, so the steady-state cost is a comparison.
        await self._sync_capabilities()
        await self._sync_capability_options()
        if self._owner_key is not None:
            self._session.interest = set(self._observable_hrefs())
        await self._apply(self._resources)
        await self.set_available()

    async def _read_device_types(self) -> tuple:
        """`/oic/d`'s `rt`, or an empty tuple if this appliance will not give it.

        Every failure here is swallowed on purpose. This is an *additional* signal —
        the board-token path resolved every appliance in this house without it — so a
        board that answers 4.04, times out, or returns something unexpected must fall
        back to the way that already worked. Letting this raise would turn a
        supplementary read into a new way for pairing to fail, on exactly the
        unfamiliar hardware it exists to help.
        """
        try:
            rep = await self._session.read_resource(["oic", "d"])
        except Exception as exc:
            self.log(f"/oic/d unavailable ({type(exc).__name__}: {exc})")
            return ()
        types = (rep or {}).get("rt")
        if isinstance(types, str):
            types = [types]
        if not isinstance(types, (list, tuple)):
            return ()
        # 'oic.wk.d' is on every device and names nothing; keeping it would only
        # make the log noisier.
        return tuple(str(t) for t in types if str(t) != "oic.wk.d")

    async def _sync_capabilities(self) -> None:
        """Bring the device's capability list in line with what the registry now maps.

        Homey fixes a device's capabilities at creation, so a registry correction
        reaches only appliances paired afterwards. That is how it should not work
        here: the range hood's mapping was wrong in its first release, and once
        fixed, the already-paired hood kept the seven broken capabilities it was
        created with and gained none of the working ones. The only remedy was to
        delete and re-add the appliance, losing its flows and history.

        Both directions matter. Adding is what delivers a fix; removing is what
        retires a capability that turned out to read nothing, and leaving those
        behind is what made the hood look supported when it was not.

        add_capability is documented as expensive, so nothing is touched unless the
        sets actually differ — on an unchanged device this costs one comparison.
        """
        # Registry order, not a set: the order a device holds its capabilities in is
        # the order Homey shows them, and the registry declares power first for every
        # appliance type. Adding alphabetically put `onoff` after everything on the
        # range hood, so the tile led with the light instead.
        ordered = self._registry.capabilities(self._resources)
        wanted = set(ordered)
        current = set(self.get_capabilities() or ())
        if wanted == current:
            return

        # add_capability appends, so this only fixes the relative order of what is
        # added now — a device created before a capability existed keeps it at the end
        # until it is re-paired. There is no reorder call in the SDK, and rebuilding
        # the whole list means removing capabilities, which breaks any Flow using them.
        for capability in [c for c in ordered if c in wanted - current]:
            try:
                await self.add_capability(capability)
                self.log(f"capability added: {capability}")
            except Exception as exc:
                self.log(f"adding {capability} failed: {exc}")

        # Removals last: a device briefly holding both sets is harmless, whereas a
        # device that has had everything removed and then fails to add is not.
        for capability in sorted(current - wanted - self._undecided()):
            # No washer meters its power, so its empty tile goes. Whether an oven or a
            # range answers -500 only while idle is unmeasured, so a tile that has ever
            # shown a number stays: removing it would break the Flows that use it.
            if (capability == "measure_power"
                    and self.get_capability_value(capability) is not None):
                continue
            try:
                await self.remove_capability(capability)
                self.log(f"capability removed: {capability}")
            except Exception as exc:
                self.log(f"removing {capability} failed: {exc}")

        # Listeners are registered in on_init against the capability list as it was
        # then, so anything added since has no listener and would accept a write
        # that goes nowhere.
        for capability in [c for c in ordered if c in wanted - current]:
            try:
                self.register_capability_listener(
                    capability, self._make_listener(capability)
                )
            except Exception as exc:
                self.log(f"listener for {capability} failed: {exc}")

    def _undecided(self) -> set:
        """Capabilities to keep although the last snapshot has nothing for them.

        Nothing is removed for a resource that is listed and has not answered yet: a
        lost reply would take the Flows that use it along.
        """
        unheard = set() if self._owner_key is None else {
            spec.capability for spec in self._registry.specs
            if spec.href in self._session.missing}
        if "/door/cvroom/0" in getattr(self._session, "missing", ()):
            # Whether the freezer reading is the freezer door depends on this one.
            unheard.add("localthings_freezer_door_open")
        return unheard

    async def _sync_device_class(self) -> None:
        """Adopt the class the registry declares for what this appliance turned out
        to be.

        One driver covers every appliance type, so driver.compose.json can only
        declare a single class and declares the neutral `other`. The actual type is
        not known until /device/0 has been read, which is here — so the class the
        registry carries (a thermostat for an air conditioner, a fan for a purifier
        or hood) has to be applied at runtime or it never takes effect and Homey
        shows every appliance as a generic device.

        Cheap and idempotent, so it runs on every start rather than only at
        creation: that is what lets a device paired before this existed pick its
        class up, and what corrects one whose registry mapping later changes.
        """
        wanted = getattr(self._registry, "device_class", None)
        if not wanted or self.get_class() == wanted:
            return
        try:
            await self.set_class(wanted)
            self.log(f"device class -> {wanted}")
        except Exception as exc:
            # A wrong class is a cosmetic problem; refusing to start over it is not.
            self.log(f"device class {wanted} rejected: {exc}")

    async def _sync_capability_options(self, lists_only: bool = False) -> None:
        """Push per-device capability options (ranges, lists, sub-capability titles).

        `lists_only` is for a pushed update, which may carry less than a full reading
        does: a range is then left as it is until the next poll.

        Done here rather than only at creation so a device paired before a fix picks
        the corrected bounds up on its next start — a slider whose range came from
        Homey's defaults instead of the appliance offers values the device refuses.

        `ui_language`, not `language`. The latter asks Homey's Python i18n, which
        resolves the *app's* language and answers 'en' whatever the user has set
        (docs/PORTING.md section 8) — the exact reason `ui_language` exists. Using it
        here meant every sub-capability title shipped in English on a Korean Homey:
        the refrigerator's compartments read "Fridge" and "Freezer" beside other
        apps' 냉방 온도, and the Korean strings in the specs were never reachable.
        Measured on the running app, where diagnostics report i18n.get_language 'en'
        and ui_language 'ko' side by side.
        """
        setter = getattr(self, "set_capability_options", None)
        if not callable(setter):
            return
        language = await compat.ui_language(self.homey)
        options = self._registry.capability_options(self._resources, language)
        own = set(self.get_capabilities())
        for capability, values in options.items():
            if capability not in own or (lists_only and "values" not in values):
                continue
            # Skip what is already applied. This runs on every poll so that a range
            # the appliance changes is followed, and re-pushing 30-odd unchanged
            # option sets every 30 seconds would be pure waste.
            if self._applied_options.get(capability) == values:
                continue
            try:
                result = setter(capability, values)
                if hasattr(result, "__await__"):
                    await result
                self._applied_options[capability] = values
            except Exception as exc:
                self.log(f"capability options for {capability} failed: {exc}")

    async def _apply(self, resources: dict, only_href: str | None = None) -> None:
        """Push every readable value into its capability.

        A spec returning None is skipped rather than written as null: a missing
        field or a stub rep must not overwrite a good value with a wrong one.
        `only_href` limits the work to one resource, for pushed updates.
        """
        # One snapshot for the fridge contact and combined alarm, even if a
        # setter yields. A scheduled poll must not bypass the pending debounce.
        doors = fridge_doors.values(resources) if fridge_doors.matches(resources) else None
        for spec in self._registry.specs:
            from_pair = doors is not None and spec.capability in fridge_doors.CAPABILITIES
            if from_pair:
                pending = getattr(self, "_door_updates", {})
                door_task = getattr(self, "_door_task", None)
                if (pending is None or pending
                        or (door_task is not None and door_task is not asyncio.current_task())):
                    continue
                if only_href is not None and only_href not in fridge_doors.SOURCES:
                    continue
            elif only_href is not None and spec.href != only_href:
                continue
            if spec.capability not in self.get_capabilities():
                continue
            rep = resources.get(spec.href)
            if not rep:
                continue
            try:
                value = doors[spec.capability] if from_pair else spec.read(rep, resources)
            except Exception as exc:
                self.log(f"read {spec.capability} failed: {exc}")
                continue
            if value is None:
                continue
            previous = self.get_capability_value(spec.capability)
            if previous != value:
                try:
                    await self.set_capability_value(spec.capability, value)
                except Exception as exc:
                    # Homey raises for an enum value it does not have on its list. That must
                    # not cost the rest of the poll: a washer that answered was shown as
                    # unreachable, most likely for this (issue #16, not confirmed there).
                    if (spec.capability, value) not in self._refused:
                        self._refused |= {(spec.capability, value)}
                        self.log(f"Homey did not take {spec.capability}={value!r}: "
                                 f"{type(exc).__name__}: {exc}")
                    continue
                await self._note_on_timeline(spec.capability, previous, value)
            await self._maybe_trigger(spec.capability, value)

    # Homey writes its own timeline line whenever a *boolean* capability with
    # insight titles changes — that is how power and the absence sensor get there,
    # and why auto dry and the self check now do. It cannot do the same for these
    # two: a number becomes a chart and nothing else, and no capability of type
    # string anywhere in Homey's own library sets `insights`, so a mode change
    # leaves no trace at all. These are written explicitly, and only these.
    _TIMELINE_CAPABILITIES = ("localthings_ac_mode", "target_temperature")

    async def _note_on_timeline(self, capability: str, previous, value) -> None:
        """Write a line to Homey's timeline for a change it cannot log itself.

        Off unless the device's `timeline_changes` setting is on. A house with
        several appliances generates a lot of these, and a timeline nobody wants is
        worse than no timeline — so the ones Homey handles natively stay native, and
        this covers only what it cannot express.

        Never raises: a failure here must not interrupt a poll, since the value has
        already been applied by this point.
        """
        if capability not in self._TIMELINE_CAPABILITIES:
            return
        if previous is None:
            # The first reading after a restart is not a change the user made.
            return
        try:
            if not (self.get_settings() or {}).get("timeline_changes"):
                return
            message = i18n.translate(
                f"timeline.{capability}", self._language,
                name=self.get_name(), value=self._label_value(capability, value),
                previous=self._label_value(capability, previous))
            await self.homey.notifications.create_notification(message)
        except Exception as exc:
            self.log(f"timeline note for {capability} failed: {exc}")

    def _label_value(self, capability: str, value) -> str:
        """The value as a user would recognise it, not as the wire spells it."""
        if capability == "target_temperature":
            return f"{value}"
        cycle = courses.label(capability, value, self._language)
        if cycle:
            return cycle
        table = "fan_mode" if capability == "localthings_fan_mode" else "ac_mode"
        key = f"{table}.{value}"
        label = i18n.translate(key, self._language)
        return str(value) if label == key else label     # a missing key comes back as is

    async def _maybe_trigger(self, capability: str, value) -> None:
        """Fire a trigger for a *sub*-capability. Homey handles the rest itself.

        Homey runs a Flow trigger named for the capability whenever
        set_capability_value changes a custom one — `<capability>_true` /
        `<capability>_false` for a boolean, `<capability>_changed` otherwise — so
        plain capabilities need no code here at all, and the cards are named to match.

        Sub-capabilities are the exception. Homey would look for a card called
        `localthings_alarm_hot_surface.2_true`, which cannot exist, so a cooktop's
        per-burner residual-heat alarm and a purifier's per-filter alarm would never
        trigger anything. Those fire the base capability's card from here.

        Change-gated on the previous value: this runs on every poll, and the
        capability's current value is already the new one by the time it is called, so
        comparing against Homey's copy would fire nothing.
        """
        if "." not in capability:
            return                      # Homey's convention covers it

        previous = self._previous.get(capability, "__unset__")
        self._previous[capability] = value
        if previous == "__unset__" or previous == value:
            return

        base = capability.split(".")[0]
        card_id = f"{base}_true" if value else f"{base}_false"
        if not isinstance(value, bool):
            card_id = f"{base}_changed"
        if card_id not in self._trigger_cards():
            return
        try:
            tokens = {} if isinstance(value, bool) else {base: str(value)}
            await self._trigger(card_id, tokens)
        except Exception as exc:
            self.log(f"trigger {card_id} for {capability} failed: {exc}")

    def _trigger_cards(self) -> set:
        """Device trigger card ids this app declares, read once from the manifest."""
        cached = getattr(self, "_trigger_card_ids", None)
        if cached is not None:
            return cached
        ids = set()
        try:
            flow = (self.homey.manifest or {}).get("flow") or {}
            for card in flow.get("triggers") or ():
                card_id = (card or {}).get("id")
                if card_id:
                    ids.add(card_id)
        except Exception as exc:
            self.log(f"reading trigger cards from the manifest failed: {exc}")
        self._trigger_card_ids = ids
        return ids

    async def _trigger(self, card_id: str, tokens: dict) -> None:
        card = self.homey.flow.get_device_trigger_card(card_id)
        result = card.trigger(self, tokens, {})
        if hasattr(result, "__await__"):
            await result

    def _label(self, capability: str) -> str:
        """A capability's own title where the device carries one, else its id.

        A message naming 'localthings_ac_mode' is technically accurate and useless to
        read; the sub-capability titles already exist for exactly this.
        """
        if self._registry is None:
            return capability
        spec = self._registry.spec_for(capability)
        if spec and spec.titles:
            return spec.titles.get(self._language) or spec.titles.get("en") or capability
        return capability

    def is_pushing(self) -> bool:
        """Backs the 'state is arriving by push' flow condition."""
        return bool(self._observing)

    # --- writes -----------------------------------------------------------

    def _make_listener(self, capability: str):
        async def listener(value, **_):
            await self._write(capability, value)

        return listener

    async def _confirm_write(self, spec, value) -> None:
        """Read the setting back until the appliance reports it, or fail the write.

        Twice, because a washing machine takes a few seconds to settle a change and can
        answer with the old value in between. The whole wait stays well inside what
        Homey allows a capability listener.
        """
        shown = None
        for _attempt in range(CONFIRM_ATTEMPTS):
            await asyncio.sleep(CONFIRM_WAIT_S)
            rep = await self._session.read_resource(spec.href.strip("/").split("/"))
            self._resources[spec.href] = rep
            shown = spec.read(rep, self._resources)
            if shown == value:
                await self.set_capability_value(spec.capability, value)
                return
        self.log(f"write {spec.capability}={value!r} was accepted and not kept: {shown!r}")
        raise RuntimeError(i18n.translate(
            self._NOT_KEPT, self._language,
            capability=self._label(spec.capability),
            value=self._label_value(spec.capability, value)))

    def _shown(self, capability: str):
        """What Homey shows, or None without the capability, for which it raises."""
        return (self.get_capability_value(capability)
                if self.has_capability(capability) else None)

    def _refusal(self, capability: str, value) -> str:
        """That the appliance refused, with the one circumstance most likely to be why.

        It gives no reason itself, and its list of supported values does not change with
        the mode, so this names what the user can look at and claims no more.
        """
        text = i18n.translate(
            "error.write_rejected", self._language,
            capability=self._label(capability), value=self._label_value(capability, value))
        mode = self._shown("localthings_ac_mode")
        if self._shown("localthings_smart_control") is False:
            hint = i18n.translate("error.smart_control_off", self._language)
        elif mode and capability not in ("localthings_ac_mode", "onoff"):
            hint = i18n.translate(
                "error.refused_in_mode", self._language,
                mode=self._label_value("localthings_ac_mode", mode))
        else:
            return text
        return f"{text} {hint}"

    def _held(self, spec, value, rep, body):
        """The value to show if `rep` already holds what is asked for, else None."""
        try:
            current = spec.read(rep, self._resources) if rep else None
        except Exception:
            current = None
        if current is None or current == value:
            return current
        # Snapping can turn a different number into the one it already holds: 3.0 °C and
        # 2.8 °C are both 37 °F, so a nudge of a Fahrenheit refrigerator's slider asks
        # for nothing, and is refused like any other no-op. Numbers only — a command
        # written back unchanged is still a command.
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and _changes_nothing(rep, body)):
            return current
        return None

    async def _holds_after_all(self, spec, value, body) -> bool:
        """Whether a repeated request was refused because it was already met.

        A unit still reporting the value from before the first request gets the request
        twice, and refuses the second. Looked at once it has had time to settle.
        """
        await asyncio.sleep(CONFIRM_WAIT_S)
        try:
            rep = await self._session.read_resource(spec.href.strip("/").split("/"))
        except Exception as exc:
            self.log(f"reading {spec.href} after a refusal failed: {exc}")
            return False
        if rep:
            self._resources[spec.href] = rep
            await self._apply_href(spec.href)
        return self._held(spec, value, rep, body) is not None

    async def _write(self, capability: str, value) -> None:
        # Pass the resources: a capability declared in both an OCF and a vendor
        # form must resolve to the one this appliance actually reports, or the
        # write goes to a path it does not have and is silently dropped.
        spec = (self._registry.spec_for(capability, self._resources)
                if self._registry else None)
        if spec is None or not spec.writable:
            raise RuntimeError(i18n.translate(
                "error.not_writable", self._language, capability=self._label(capability)))

        rep = self._resources.get(spec.href) or {}
        try:
            if spec.accepts is not None:
                accepted = spec.accepts(self._resources)
                if not accepted:
                    raise RuntimeError(i18n.translate(
                        "error.cycles_not_listed", self._language,
                        capability=self._label(capability)))
                if value not in accepted:
                    raise ValueNotAdvertised(value, accepted)
            payload = spec.write(value, rep)
        except ValueNotAdvertised as refused:
            # The unit's own supported-value list lacks it. Name that list: it is
            # the only record of what the gate saw, and a refused write sends
            # nothing so there is no log line either. See ValueNotAdvertised.
            self.log(
                f"write {capability}={value!r} refused by {spec.href} "
                f"supportedModes {refused.supported!r}")
            kind = NeverOffered if refused.lasting else RuntimeError
            raise kind(i18n.translate(
                "error.value_not_advertised", self._language,
                value=self._label_value(capability, value),
                supported=", ".join(
                    str(self._label_value(capability, item)) for item in refused.supported))
            ) from refused
        if payload is None:
            # This app never declared the value; refuse rather than send
            # something the appliance will silently drop.
            raise RuntimeError(i18n.translate(
                "error.value_unsupported", self._language, value=value))

        # A write asking for the value the device already holds is refused
        # ("controlResponse result False"), which surfaced as a spurious error
        # whenever the requested value happened to match. Nothing needs sending.
        #
        # The appliance has to say so itself. Notifications get lost, and the cache was
        # once wrong about an air conditioner's power for three minutes, in which every
        # request to switch it off ended here as a success and none was sent.
        path_segs, body = payload
        # Due to be read again means it may be changing by itself right now, and a
        # reading from before the change would be believed.
        moving, pushed = spec.href in self._rereads, self._last_notify_at
        repeat = self._held(spec, value, rep, body) is not None
        hurry = {"first_wait": URGENT_WAIT_S} if spec.urgent else {}
        if spec.confirm or repeat:
            try:
                rep = await self._session.read_resource(
                    spec.href.strip("/").split("/"), **hurry)
                if rep:
                    self._resources[spec.href] = rep
            except Exception as exc:
                self.log(f"reading {spec.href} before the write failed: {exc}")
                rep = {}
            held = self._held(spec, value, rep, body)
            repeat = repeat or held is not None
            # Asked again: a mode write may have finished, or a push come in, while this
            # reading waited its turn. Sending one too many is the harmless mistake, except
            # for a cycle: one owner's dryer starts when it is given one.
            moving = (moving or spec.href in self._rereads
                      or pushed != self._last_notify_at)
            if held is not None and (spec.confirm or not moving):
                await self.set_capability_value(capability, held)
                await self._apply_href(spec.href)
                return

        # Guard before sending: the notification for this write can arrive while
        # the device is still reporting the old value.
        self._settling["/" + "/".join(path_segs)] = time.monotonic() + WRITE_SETTLE_S
        self.log(f"write {capability}={value!r} -> /{'/'.join(path_segs)} {body}")
        try:
            response = await self._session.write(path_segs, body, **hurry)
            refused = not Session.write_accepted(response)
        except WriteRefused as exc:
            response, refused = exc, True
        if refused:
            self.log(f"write {capability} refused, device said: {response}")
            # An urgent write may have gone out twice, with the first one answered late.
            if (repeat or spec.urgent) and await self._holds_after_all(spec, value, body):
                return
            raise RuntimeError(self._refusal(capability, value))

        for href in spec.also_moves:
            if href in self._resources:
                self._reread_later(href, time.monotonic() + WRITE_SETTLE_S)

        if spec.confirm:
            await self._confirm_write(spec, value)
            return

        # Optimistic apply, so the tile reflects the change before the next poll.
        # Merge the body actually sent and re-read it through the spec, so the tile
        # shows what the device received rather than what was requested — the two
        # differ whenever the value had to be snapped to the increment.
        merged = self._resources.setdefault(spec.href, {})
        _fold_write_into(merged, body)
        try:
            applied = spec.read(merged, self._resources)
        except Exception:
            applied = None
        await self.set_capability_value(
            capability, value if applied is None else applied
        )

