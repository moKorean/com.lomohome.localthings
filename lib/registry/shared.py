"""Specs shared across appliance types.

Almost every registry in the reference composes `common.UNIVERSAL` and
`common.POWER` before adding anything of its own, and several share
`operational.OPERATIONAL_STATE`, the laundry sound settings and the water
resources. Mirroring that here means a new type costs its distinctive resources
only, and a fix to a shared reading reaches every type at once.

Field names come from the reference's capabilities/{common,operational,laundry}.py.
Where a resource exists in both an OCF-standard and a vendor form, both are declared
and presence-gated: a given board carries one or the other, so only one binds.
"""

from ..resources import is_stub_rep
from . import fridge_doors
from .base import Spec, as_float, as_int

# --- helpers ---------------------------------------------------------------


def has_sensor_type(sensor_type: str):
    """Presence gate for a reading inside `/sensors/vs/0`'s items[] array.

    Without this the capability binds whenever the *resource* exists, which is not
    the same question: `/sensors/vs/0` is one resource carrying a variable list, and
    a board that reports only a CleanLevel was still given dust, fine dust, super
    fine dust and CO2 tiles, every one of them blank forever. `None` from a reader
    means "leave the capability alone", so nothing raised and the suite stayed green
    — the exact shape `tests/test_no_dead_mappings.py` was written for, except that
    this one is per-unit and so invisible to a check run over dump files.

    Adopted from the reference on 2026-09-12 (its #414, an AVT-WW-TP1-22-TOUCHOTN
    purifier listing a single sensor type).

    **Listing a type is not proof the hardware behind it is real.** The reference
    records a board (its #166) that lists all five and reports permanent zeros on
    units the owner confirms have no such sensor. That is a different problem and
    not one worth hiding a working reading over; this gate only ever removes a
    reading the appliance never mentions at all.

    The stub carve-out is what keeps a not-yet-populated `/device/0` from dropping
    every sensor on the device: an echoed `{"href": ...}` has no items[] to look in,
    and treating that as "the board has no sensors" would unbind them on first sight
    and leave them unbound.
    """

    def exists(rep, _resources) -> bool:
        if is_stub_rep(rep):
            return True
        return any(
            isinstance(item, dict)
            and str(item.get("x.com.samsung.da.type")) == sensor_type
            for item in (rep.get("x.com.samsung.da.items") or ())
        )

    return exists


def flag(field: str, on: str = "On"):
    """Read a `<field>: "On"|"Off"` boolean."""

    def read(rep, _resources):
        value = rep.get(field)
        return None if value is None else str(value) == on

    return read


def boolean(field: str):
    """Read a genuinely boolean field, as the OCF-standard resources use."""

    def read(rep, _resources):
        value = rep.get(field)
        return None if value is None else bool(value)

    return read


def text(field: str):
    def read(rep, _resources):
        value = rep.get(field)
        return None if value is None else str(value)

    return read


def write_flag(path: list, field: str, on="On", off="Off"):
    def write(value, _rep):
        return path, {field: on if value else off}

    return write


def write_boolean(path: list, field: str):
    def write(value, _rep):
        return path, {field: bool(value)}

    return write


# --- power -----------------------------------------------------------------
# The OCF form carries a real boolean in `value`; the vendor form an On/Off string.

POWER = (
    Spec("onoff", "/power/0", boolean("value"),
         write_boolean(["power", "0"], "value")),
    Spec("onoff", "/power/vs/0", flag("x.com.samsung.da.power"),
         write_flag(["power", "vs", "0"], "x.com.samsung.da.power")),
)

# --- child lock ------------------------------------------------------------

FIELD_KIDS_LOCK = "x.com.samsung.da.kidsLock"


def _read_vendor_kids_lock(rep, _resources):
    """The vendor kids-lock, which reports `Ready`/`Run` — not `On`/`Off`.

    This was read through the generic On/Off `flag` helper, which meant a locked
    appliance reported unlocked: `Run` is not `On`, so the value was False either
    way and the capability could never be true. Reference #181/#183 name the
    vocabulary; every dump in their corpus reports one of those two.
    """
    value = rep.get(FIELD_KIDS_LOCK)
    return None if value is None else str(value) != "Ready"


# Both kids-lock surfaces are read-only. Reference #181/#183 measured it: the
# write sent `Enable`, a value no dump has ever reported back, and the reporter
# confirmed that writing the *correct* value (`Run`) still answered 4.05. The
# SmartThings app offers no control for it either — the resource is genuinely
# read-only on this hardware, not merely wrong-valued. Offering a switch that
# always fails is worse than offering a reading.
#
#
# Hence a capability of its own rather than the writable `localthings_child_lock`.
#
# Both examples this comment used to give for keeping the writable form have since
# been disproved, which is worth stating plainly. The induction cooktop's `childLock`
# on `/cooktop/status/vs/0` was described here as "verified on the unit here"; it
# answers 4.05 to a POST, measured with the owner at the appliance, and that cooktop
# now uses the read-only form. The water purifier's lock was given as `/lock/vs/0`,
# a resource that does not exist on that family at all.
#
# The split still earns its keep: the water purifier really does lock, through three
# separate fields on `/status/lock/vs/0` with a write contract the reference carries,
# and one shared capability would force a choice between a toggle that errors on every
# kids-lock appliance and no control on the purifier. Both forms carry the same title,
# so the split is invisible: one appliance shows a switch, another a reading.
CHILD_LOCK = (
    Spec("localthings_child_lock_state", "/kidslock/0", boolean("value")),
    Spec("localthings_child_lock_state", "/kidslock/vs/0", _read_vendor_kids_lock,
         # Only when the OCF form is absent, or an appliance carrying both would
         # bind the same capability twice.
         exists=lambda rep, resources: "/kidslock/0" not in resources),
)

# --- remote control -------------------------------------------------------
# Read-only everywhere: it is the device's own gate on accepting writes, not a
# setting to flip from here.

REMOTE_CONTROL = (
    Spec("localthings_smart_control", "/remotectrl/0", boolean("value")),
    Spec("localthings_smart_control", "/remotectrl/vs/0",
         flag("x.com.samsung.da.remoteControlEnabled", on="true")),
)

# --- alarms ---------------------------------------------------------------

# Codes that mean "nothing wrong" rather than a fault. The explicit entries are
# spellings that carry no suffix; everything else is caught by the `_OFF` rule
# below.
_ALARM_IDLE = {"none", ""}
# `none` is how a Family Hub marks a slot that is not firing: it lists every alarm type
# it knows by its plain name, with no `_OFF`, and that state is the only thing saying so.
_ALARM_CLEARED = {"deleted", "cleared", "none"}

# Samsung marks a slot's idle state by suffixing the family name with `_OFF`, and
# this reader used to know only two of those spellings by hand. Measured against the
# reference dumps before the rule changed: of 49 dumps that bind this capability, 18
# reported an alarm and **13 of those were `_OFF` sentinels** — `OV_E_OFF` on every
# oven, range and microwave dump (7), `AC_V_0002_OFF` (4), `FilterAlarm_OFF` (2).
#
# Our own units only escaped it because they also set `state: Deleted` on those
# entries; boards that send no state at all did not.
#
# What makes the suffix rule safe rather than a guess is the four dumps reporting a
# bare `FilterAlarm` — same family, no suffix, a genuine alarm. The suffix is the
# discriminator, not the family name.
#
# `_E000` is the same thing said as a number. System air conditioners fill the error
# row with `DA_SAC_E_E000`, state Created, at all times, running or not: error zero.
_ALARM_IDLE_SUFFIXES = ("_off", "_e000")

# Not a fault, and not this capability's business: the third slot on the CAC boards
# carries a `DA_SAC_M_*` code that tracks whether the unit is *running* — measured
# over eight hours across four units, `_OFF` on 110 of 110 samples with the unit off
# and a number on 58 of 58 with it on. It is exposed on its own as
# `localthings_operation_state_code`, so leaving it here reports a healthy running
# appliance as alarming, which is what a user reported.
_ALARM_NOT_FAULTS = ("DA_SAC_M",)


def _is_idle_code(code: str) -> bool:
    lowered = code.strip().lower()
    return (
        lowered in _ALARM_IDLE
        or lowered.endswith(_ALARM_IDLE_SUFFIXES)
        or code.strip().startswith(_ALARM_NOT_FAULTS)
    )


def read_active_alarm(rep, _resources):
    """Every alarm the device still considers active, or 'none'.

    Cleared entries stay in the array, so items[0] would report a stale code as
    current — observed directly on the air conditioner.

    **All active codes, not the first one.** Reporting only the first made the tile
    depend on slots that have nothing to do with each other: a user saw a running
    air conditioner's state code presented as its alarm, and the reason it surfaced
    was that it was the only slot on that unit not marked Deleted. Joining them is
    what the reference does too, and it means one slot can no longer hide another.
    """
    items = rep.get("x.com.samsung.da.items")
    if not isinstance(items, list):
        return None
    active = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("x.com.samsung.da.state", "")).strip().lower() in _ALARM_CLEARED:
            continue
        # A row with no state at all that has never fired is dated all zeros.
        if ("x.com.samsung.da.state" not in item and
                str(item.get("x.com.samsung.da.triggeredTime", "")).startswith("0000-00-00")):
            continue
        code = str(item.get("x.com.samsung.da.code", "")).strip()
        if code and not _is_idle_code(code) and code not in active:
            active.append(code)
    return ", ".join(active) if active else "none"


ALARMS = (Spec("localthings_alarm_code", "/alarms/vs/0", read_active_alarm),)

# --- energy ---------------------------------------------------------------

HREF_ENERGY = "/energy/consumption/vs/0"


# What some switched-off air conditioners report in place of a wattage.
_NO_POWER_READING = 65278.0


def read_power_watts(rep, resources):
    """Instantaneous draw, or None when the device is not reporting one.

    Negative values are a not-measuring sentinel, seen as -500 W on an idle
    induction cooktop; publishing them would put nonsense in energy history.

    The unit is watts on every board but one: the MIM-H04 kit reports `1.034000` with
    `KW`. That kit's indoor heads also go on serving their last wattage after they are
    switched off. They are the only ones to report `capacity`, which is what tells them
    from a board whose reading while off is genuine standby draw.
    """
    watts = as_float(rep.get("x.com.samsung.da.instantaneousPower"))
    if watts == _NO_POWER_READING:
        # None would leave the last running wattage on the tile.
        return 0.0 if _switched_off(resources) else None
    if watts is None or watts < 0:
        return None
    if "x.com.samsung.da.capacity" in rep and _switched_off(resources):
        return 0.0
    unit = str(rep.get("x.com.samsung.da.instantaneousPowerUnit") or "W")
    return round(watts * 1000, 1) if unit.strip().lower() == "kw" else watts


def _switched_off(resources) -> bool:
    """Every power switch the unit has says off.

    Every one, because a heat pump has a second for hot water (`/power/dhw/vs/0`) and
    draws a kilowatt on it with the room side off.
    """
    off = []
    for href, rep in (resources or {}).items():
        if not href.startswith("/power/") or not isinstance(rep, dict):
            continue
        if "value" in rep:
            off.append(rep["value"] is False)
        elif "x.com.samsung.da.power" in rep:
            off.append(str(rep["x.com.samsung.da.power"]).strip().lower() == "off")
    return bool(off) and all(off)


def _meters_power(rep, _resources) -> bool:
    """Whether the appliance has a wattmeter behind `instantaneousPower`.

    Every washer, dryer, dishwasher and microwave dump that carries the field reports
    the literal `-500` in it, off, idle and running alike, so those appliances have no
    meter. The reading was already withheld, but the capability stayed and a user saw a
    washing machine that never drew any power (issue #3). A tile that can never fill is
    a claim the app cannot keep, so it is not offered.
    """
    reported = as_float(rep.get("x.com.samsung.da.instantaneousPower"))
    return reported is not None and reported != -500


def _kwh(field: str):
    def read(rep, _resources):
        total = as_float(rep.get(field))
        if total is None:
            return None
        unit = str(rep.get("x.com.samsung.da.cumulativeUnit") or "Wh").strip().lower()
        return total / 1000.0 if unit == "wh" else total

    return read


ENERGY = (
    # Not every appliance meters instantaneous draw — a range hood reports only a
    # cumulative total. Offering the capability anyway left a power tile that could
    # never show a number, which reads as a broken app rather than as an appliance
    # without the sensor.
    Spec("measure_power", HREF_ENERGY, read_power_watts,
         exists=_meters_power),
    Spec("meter_power", HREF_ENERGY, _kwh("x.com.samsung.da.cumulativePower")),
    # A second, independently varying running total that some boards report
    # alongside cumulativePower — the refrigerator gives 15496 against 884883, so
    # they are counting different things rather than duplicating one figure. The
    # reference exposes both for the same reason. Presence-gated: most appliances
    # have only the first.
    Spec("meter_power.consumption", HREF_ENERGY,
         _kwh("x.com.samsung.da.cumulativeConsumption"),
         exists=lambda rep, _r: "x.com.samsung.da.cumulativeConsumption" in rep,
         titles={"en": "Consumption", "ko": "소비 전력량"}),
)

# --- water ---------------------------------------------------------------

def _read_water_litres(rep, _resources):
    """Lifetime water, which the appliance counts in millilitres.

    Published as it arrived and labelled litres until 2027-01-01, so a washer showed
    36 million of them (issue #9). Nothing on the resource names a unit; the reference
    settled it against the SmartThings app's own figure.
    """
    total = as_float(rep.get("x.com.samsung.da.cumulativeWater"))
    return None if total is None else round(total / 1000, 1)


WATER_METER = (
    Spec("localthings_water_total", "/water/consumption/vs/0", _read_water_litres),
)


def _filter_percent(rep, _resources):
    """Filter life used, as the percentage the device already reports.

    `filterUsage` is a percentage, not a running total to be divided by
    `filterCapacity` — that division was this function's original guess and it was
    wrong on every device checked. `filterCapacity` is the filter's rated life in
    `filterCapacityUnit`, which is `Hour` on all of them, so it is a duration and
    not a denominator for a percentage.

    The evidence: an air conditioner reporting usage 100 with capacity 180 also
    reports `filterStatus: wash`. Dividing gives 56%, which would not be a filter
    due for washing; 100% is. Two more filters on the same unit (27 of 2400) and a
    range hood (80 of 60 — usage above capacity, which a fraction cannot even
    express) agree.
    """
    used = as_float(rep.get("x.com.samsung.da.filterUsage"))
    if used is None:
        return None
    return round(min(max(used, 0.0), 100.0), 1)


def read_filter_alarm(rep, _resources):
    status = rep.get("x.com.samsung.da.filterStatus")
    if status is None:
        return None
    return str(status).strip().lower() not in ("normal", "")


WATER_FILTER = (
    Spec("localthings_filter_usage.water", "/filter/waterfilter/vs/0",
         _filter_percent, titles={"en": "Water filter", "ko": "정수 필터"}),
    Spec("localthings_alarm_filter.water", "/filter/waterfilter/vs/0",
         read_filter_alarm, titles={"en": "Water filter", "ko": "정수 필터"}),
)

# --- firmware / self check ------------------------------------------------

FIRMWARE = (
    Spec("localthings_firmware_update", "/otninformation/vs/0",
         flag("x.com.samsung.da.newVersionAvailable", on="true")),
)

SELF_CHECK = (
    Spec("localthings_selfcheck", "/selfcheck/vs/0",
         text("x.com.samsung.da.status")),
)

# --- operational state ---------------------------------------------------
# The cycle-driven types (washer, dryer, dishwasher, air dresser) all report here.

HREF_OPERATIONAL = "/operational/state/vs/0"

# The vendor state vocabulary, mapped to whether a cycle is actually running.
_ACTIVE_STATES = {"run", "running", "start", "started", "active"}


def _machine_state(rep, _resources):
    return text("x.com.samsung.da.state")(rep, _resources)


def _state_is_active(rep) -> bool:
    """Whether `state` names a running cycle. Shared by the three readings below
    so they cannot disagree about what "running" means."""
    return str(rep.get("x.com.samsung.da.state") or "").strip().lower() in _ACTIVE_STATES


def _cycle_active(rep, _resources):
    state = str(rep.get("x.com.samsung.da.state") or "").strip().lower()
    if not state:
        return None
    # 'Finish' in progress means the cycle ended even while state still reads run.
    if str(rep.get("x.com.samsung.da.progress") or "") == "Finish":
        return False
    return state in _ACTIVE_STATES


def _progress_percent(rep, _resources):
    """Percent through the cycle, 0 whenever one is not running.

    The idle clamp is the reference's rule, adopted 2026-09-12 (its commit
    "Read an idle oven's progress as 0"). Range firmware **parks
    `progressPercentage` at 1 while Ready** — on every range dump it has and on
    the TP2X wall oven — and still reads 1 a second into a timed bake, so the raw
    field passed through meant an idle oven permanently showing 1% and a real
    bake looking identical to it. The board's own number is used unchanged while
    a cycle is active; this only overrides the parked value.
    """
    if str(rep.get("x.com.samsung.da.progress") or "") == "Finish":
        return 100
    if not _state_is_active(rep):
        return 0
    return as_int(rep.get("x.com.samsung.da.progressPercentage"))


def _remaining_minutes(rep, _resources):
    """Minutes left on the cycle.

    **`HH:MM:SS` is the only form any dump actually uses** — all twenty in the
    reference's fixtures, across washers, dryers, dishwashers, AirDressers, ovens and
    microwaves, from `00:00:00` idle to `04:09:00` running. This used to accept digit
    strings only, so it returned None on every one of them: a washer with 3h35m left
    published nothing at all, and the failure was invisible because None means "leave
    the capability alone" rather than raising.

    The bare-digit branch is kept because it costs one line and some board may yet
    send it, but nothing has been seen to.
    """
    # The firmware freezes `remainingTime` at '00:01:00' after a cycle ends
    # rather than clearing it, so a finished machine reported "1 minute left"
    # for as long as it sat there. `progress` reaching Finish is the signal the
    # reference keys on, and it is narrower than "not running": it fires on the
    # exact quirk without suppressing a genuine reading from a board whose state
    # field lags. Adopted 2026-09-12 from its `_completion_minutes`.
    if str(rep.get("x.com.samsung.da.progress") or "") == "Finish":
        return 0
    raw = str(rep.get("x.com.samsung.da.remainingTime")
              or rep.get("remainingTime") or "").strip()
    if not raw:
        return None
    if ":" in raw:
        try:
            parts = [int(p) for p in raw.split(":")]
        except ValueError:
            return None
        if len(parts) == 3:
            hours, minutes, seconds = parts
        elif len(parts) == 2:
            hours, minutes, seconds = 0, *parts
        else:
            return None
        return round((hours * 3600 + minutes * 60 + seconds) / 60)
    if not raw.isdigit():
        return None
    if len(raw) > 4:
        padded = raw.zfill(6)
        return int(padded[:2]) * 60 + int(padded[2:4])
    return int(raw)


OPERATIONAL = (
    Spec("localthings_machine_state", HREF_OPERATIONAL, _machine_state),
    Spec("localthings_cycle_active", HREF_OPERATIONAL, _cycle_active),
    Spec("localthings_progress", HREF_OPERATIONAL, _progress_percent),
    Spec("localthings_remaining_minutes", HREF_OPERATIONAL, _remaining_minutes),
)

# Homey only offers numeric measure_/meter_ capabilities as tile indicators.
# Keep the original capability (and its Flows/Insights) alongside this alias.
LAUNDRY_REMAINING_INDICATOR = (
    Spec("measure_remaining_minutes", HREF_OPERATIONAL, _remaining_minutes),
)

# --- cycle control -------------------------------------------------------
# Starting, pausing and stopping a program, by writing the state field the four
# readings above only read. Taken from the reference field for field: its
# OPERATIONAL_STATE exposes start/pause/stop as buttons posting
# `x.com.samsung.da.state` = Run / Pause / Ready to this same resource, and its
# STOP_BUTTON is shared with the oven family.
#
# No hardware here runs a cycle — no washer, dryer, dishwasher, air dresser, oven
# or microwave — so unlike the air conditioner's writes this one has never been
# read back off an appliance. It is bound anyway because the reference drives real
# machines with exactly this payload, but that is the whole of the evidence, and
# the induction cooktop is the standing reminder of what a plausible-looking write
# is worth: see `docs/BACKLOG.md`.

# The vendor spellings, from the reference's _SAMSUNG_STATE_TO_OCF. Anything not
# listed reads as stopped rather than as nothing: a state this table has not seen
# is still not a running cycle, and returning None would leave the picker showing
# whatever it held last.
_CYCLE_STATE_TO_CONTROL = {
    "run": "start",
    "running": "start",
    "start": "start",
    "started": "start",
    "active": "start",
    "pause": "pause",
    "paused": "pause",
}

# What each control value posts back. `stop` is Ready, not Stop: Ready is the
# payload the reference sends and `Stop` appears in its table only as a state some
# boards report.
_CONTROL_TO_STATE = {
    "start": "Run",
    "pause": "Pause",
    "stop": "Ready",
}

FIELD_STATE = "x.com.samsung.da.state"


def _read_cycle_control(rep, _resources):
    """The cycle's own state, expressed in the three values that can be written.

    Doubles as the picker's current position, which is what keeps this capability
    honest: it is not a write-only command that reads blank forever, and a start
    asked of an already-running machine is short-circuited by the write path
    instead of being sent and refused.
    """
    state = str(rep.get(FIELD_STATE) or "").strip()
    if not state:
        return None
    # A cycle that has reached Finish is over, whatever the state field still says
    # — the same firmware quirk `_cycle_active` guards against.
    if str(rep.get("x.com.samsung.da.progress") or "") == "Finish":
        return "stop"
    return _CYCLE_STATE_TO_CONTROL.get(state.lower(), "stop")


def _write_cycle_control(value, _rep):
    state = _CONTROL_TO_STATE.get(value)
    return None if state is None else (["operational", "state", "vs", "0"],
                                       {FIELD_STATE: state})


def _write_cycle_stop_only(value, _rep):
    """The oven family's writer: stop, and nothing else.

    The reference gives ovens, ranges and microwaves `STOP_BUTTON` alone — no start
    and no pause — while the laundry types get all three. That difference is
    reproduced rather than smoothed over. Returning None for the other two makes
    the write path refuse them by name ("this appliance does not support X"),
    which is the same treatment any undeclared value gets.
    """
    return None if value != "stop" else _write_cycle_control(value, _rep)


CYCLE_CONTROL = (
    Spec("localthings_cycle_control", HREF_OPERATIONAL,
         _read_cycle_control, _write_cycle_control),
)

# Oven, range and microwave. Same capability and same reading; only stop is sent.
CYCLE_STOP_ONLY = (
    Spec("localthings_cycle_control", HREF_OPERATIONAL,
         _read_cycle_control, _write_cycle_stop_only),
)

# --- sound ---------------------------------------------------------------

def _sound_volume_options(rep, _resources) -> dict:
    """Volume bounds from the appliance, not from Homey's number defaults.

    The verified air conditioners report 0-3 in steps of 1. A slider inheriting a
    wider default range would show positions the appliance has no value for.
    """
    options = {}
    low = as_int(rep.get("minLevel"))
    high = as_int(rep.get("maxLevel"))
    step = as_int(rep.get("resolution"))
    if low is not None:
        options["min"] = low
    if high is not None:
        options["max"] = high
    if step:
        options["step"] = step
    return options


# Unusually for this codebase, these resources use plain OCF field names with no
# vendor prefix (`mode`, `level`, `tone`, `deviceType`). That is what three air
# conditioners actually report, so the names are confirmed rather than assumed.
#
# All of them stay read-only. The volume resource advertises min/max/resolution,
# which looks like an invitation to write it, but no write has been observed and
# the reference exposes it read-only too — a control that looks settable and is
# silently refused is worse than a reading. The reference does make mode and tone
# writable; its own note on the tone write says it was "inferred from the read
# alone" and "needs live confirmation", which is exactly the kind of claim this
# app does not ship as a control.
#
# Each is bound by href, so a board gets only the ones it serves. Six of the
# reference's dumps carry some part of this surface and the AWM-US-M64
# washer-dryer (its #784) carries all of it; `/settings/sound/voice/vs/0` is
# left out because its `supportedVoices` are opaque voice-pack ids with nothing
# to render them as.
SOUND = (
    Spec("localthings_sound_mode", "/settings/sound/mode/vs/0", text("mode")),
    Spec("localthings_sound_volume", "/settings/sound/volume/vs/0",
         lambda rep, _r: as_int(rep.get("level")),
         options=_sound_volume_options),
    # Which of the board's numbered tones plays while sound mode is `tone`. The
    # value is an opaque index ("11" of "1".."11"), so it is a reading and not a
    # picker — naming them would be inventing labels the board never gives.
    Spec("localthings_sound_tone", "/settings/sound/tone/vs/0", text("tone")),
    # `deviceType` names where the sound comes out ("speaker"), and `alarmInMute`
    # says whether the alarm is currently silenced. Both read-only for the same
    # reason as the two above: no sibling field advertises either as settable,
    # and this family has already shown that a resource answering a write is no
    # evidence it honoured one.
    Spec("localthings_sound_output", "/settings/sound/output/vs/0",
         text("deviceType")),
    Spec("localthings_sound_muted", "/settings/sound/output/vs/0",
         lambda rep, _r: str(rep.get("alarmInMute")).strip().lower() == "true"
         if rep.get("alarmInMute") is not None else None,
         exists=lambda rep, _r: "alarmInMute" in rep),
)

# --- doors ---------------------------------------------------------------


def is_door(href: str) -> bool:
    """Whether `href` is one of the resources `_open_states` reads."""
    return href == "/doors/vs/0" or href.startswith(("/door/", "/kimchidoors/"))


def _open_states(resources) -> list:
    """Every door state this appliance reports, from wherever it reports it.

    Samsung fridges expose doors twice: an aggregate at /doors/vs/0 with an items[]
    array, and per-door resources at /door/<name>/vs/0. Which of the two actually
    tracks the door is *per model*, and an earlier version of this code assumed the
    per-door resource always won:

      - the one-door convertible cabinets keep /door/onedoorfreezer/vs/0 current and
        leave the aggregate stuck at Close
      - the plain fridge is the other way round. Its door lives in the aggregate;
        /door/onedoorfreezer/vs/0 exists but never moves, which stands to reason on a
        unit that is not a one-door freezer at all

    Binding only the per-door resource therefore fixed one model and broke the other.
    So every source is read and any of them reporting Open counts. That is safe
    against the staleness actually observed — a stale source sits at Close — and it
    needs no per-model knowledge of which resource is the live one.
    """
    states = []
    for href, rep in (resources or {}).items():
        if not isinstance(rep, dict):
            continue
        if href == "/doors/vs/0":
            for item in rep.get("x.com.samsung.da.items") or ():
                if isinstance(item, dict):
                    state = item.get("x.com.samsung.da.openState") or item.get("openState")
                    if state is not None:
                        states.append(state)
        elif is_door(href):
            # `/kimchidoors/<slot>/vs/0` is a third spelling, on the
            # three-compartment kimchi refrigerators. It was missed until
            # 2026-08-10: the one-door variant reports `/door/onedoorkimchi/vs/0`
            # and matched the prefix above, so the door looked covered on that
            # family while the three-compartment one lost its only contact switch.
            # Only the top compartment reports one; the other two appear to have
            # none, which is why nothing here assumes a door per slot.
            state = rep.get("openState")
            if state is None:
                state = rep.get("x.com.samsung.da.openState")
            if state is not None:
                states.append(state)
    return states


def read_any_door_open(_rep, resources):
    """True when any door this appliance reports is open."""
    if fridge_doors.matches(resources):
        return fridge_doors.values(resources)["alarm_contact"]
    states = _open_states(resources)
    if not states:
        return None
    return any(str(s).strip().lower() in ("open", "opened", "true") for s in states)


def read_open_state(rep):
    """A single door resource's open state, checking both field spellings.

    Most /door/* resources report a bare `openState`; the family that carries
    /door/onedoorfreezer/vs/0 reports it vendor-prefixed. Looking up one name only
    leaves the capability bound and permanently blank.
    """
    state = rep.get("openState")
    if state is None:
        state = rep.get("x.com.samsung.da.openState")
    if state is None:
        return None
    return str(state).strip().lower() in ("open", "opened", "true")


# One capability, every source. Anchored on the aggregate because all three verified
# refrigerators carry it; the second spec covers a unit that has only a per-door
# resource. Both read the union, so whichever binds gives the same answer.
DOORS = (
    Spec("alarm_contact", "/doors/vs/0", read_any_door_open),
    Spec("alarm_contact", "/door/onedoorfreezer/vs/0", read_any_door_open,
         exists=lambda _rep, resources: "/doors/vs/0" not in resources),
)


def _freezer_door_is_its_own(_rep, resources) -> bool:
    """False on the boards whose `/door/freezer/0` is not the freezer door.

    Every two-door TP1X_REF_21K anyone has opened the doors of got it wrong. On three it
    is the fridge door XOR the freezer door, so opening the fridge alone reads as the
    freezer open (reference #1091, #1322; this repository's #10), and on the fourth it
    never reports the freezer at all (#1091). Undoing the XOR is not enough: a fridge
    door left ajar reads the same as both doors open (#10). Three-door units of that
    board are untested and keep theirs.
    """
    model = (resources.get("/information/vs/0") or {}).get("x.com.samsung.da.modelNum")
    return (str(model).split("|")[0] != "TP1X_REF_21K"
            or "/door/cvroom/0" in resources)


# One per compartment, beside the contact above and not in place of it. A Family Hub
# opens all of them together when an upper door opens (reference #1137, #1171), and the
# appliance itself says so; nothing here can tell which door it was.
COMPARTMENT_DOORS = (
    Spec("localthings_cooler_door_open", "/door/cooler/0",
         lambda rep, _r: read_open_state(rep)),
    Spec("localthings_freezer_door_open", "/door/freezer/0",
         lambda rep, _r: read_open_state(rep), exists=_freezer_door_is_its_own),
    Spec("localthings_cvroom_door_open", "/door/cvroom/0",
         lambda rep, _r: read_open_state(rep)),
)


# --- the set every type starts from --------------------------------------
UNIVERSAL = ALARMS + ENERGY + FIRMWARE + SELF_CHECK + REMOTE_CONTROL + CHILD_LOCK
