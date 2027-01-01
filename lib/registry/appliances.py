"""The remaining appliance types.

Ported from the reference integration's registries: board tokens, resource hrefs and
field names all come from `by_type/*.py` and `capabilities/*.py`, which is the
authority for them.

**None of these has been verified against real hardware.** Only the air conditioner
and induction cooktop, which live in their own modules, have. The rest were built
from the reference's field definitions, so a wrong reading is possible where its
comments left a shape ambiguous. What is safe to say is that each type is recognised
rather than reported as unsupported, and that the shared core — power, child lock,
alarms, energy, cycle state — is the same code already working on two device types.

Writes follow the reference's judgments. Where it exposes a bare On/Off option as a
switch, so does this; where it deliberately leaves something read-only under its
don't-guess rule, so does this. Nothing that applies heat is writable.
"""

from ..resources import is_stub_rep
from . import courses, ehs_cycle, shared
from .base import (
    FAHRENHEIT_STEP,
    Registry,
    Spec,
    ValueNotAdvertised,
    as_float,
    as_int,
    from_celsius,
    is_fahrenheit,
    to_celsius,
)

# --- the running cycle ----------------------------------------------------
#
# `/course/vs/0`'s options[] carries the selected cycle as `Course_<hex>`, and the
# hex is only meaningful together with the course table it came from: a washer and
# a dryer share twenty codes and not one of them agrees (`1d` is Super Speed or
# Towels). The appliance names its own table in `/st/washercourse/vs/0` or
# `/st/dryercourse/vs/0`, so that is what picks the catalog — not the registry the
# device was routed to. Measured: `washer_dryer_onebody_awm` is a washer that
# reports `dryercourse`/Table_03, and labelling it from the washer catalog would
# have renamed every one of its cycles.
#
# The disagreement is not only washer-versus-dryer. Washer Table_00 and Table_02 are
# the same appliance two generations apart and share eleven codes, of which ten mean
# something else (`70` is Heavy Duty on one, Towels on the other). So there is one
# capability per *table*, not per appliance: Homey declares an enum's values and
# their names in the manifest, so one id cannot carry two tables' meanings.
#
# A code the table's catalog does not name reads as nothing rather than borrowing
# another generation's label. The FlexWash is the case in point — it reports
# `Table_00_Course_A5` on the washer resource, and `a5` is a *dryer* Table_00 code,
# so it stays blank instead of being named out of the wrong catalog.

HREF_COURSE = "/course/vs/0"
HREF_WASHER_COURSE = "/st/washercourse/vs/0"
HREF_DRYER_COURSE = "/st/dryercourse/vs/0"


def _course_option(rep, prefix: str) -> str | None:
    """The value half of a `<prefix>_<value>` entry in `/course/vs/0`'s options[]."""
    for option in (rep or {}).get("x.com.samsung.da.options") or ():
        if isinstance(option, str) and option.startswith(f"{prefix}_"):
            return option.split("_", 1)[1]
    return None


def _course_code(rep) -> str | None:
    """The selected cycle's hex code, from the `Course_<hex>` options token."""
    return _course_option(rep, "Course")


def _read_table_cycle(field: str, family: str, table_id: str, catalog: dict):
    """Read the cycle only when the appliance's own table is this spec's table.

    One spec per table, because the tables are disjoint vocabularies: washer
    Table_00 and Table_02 share eleven codes and ten disagree. Comparing the table
    id here is what keeps a Table_00 machine from being labelled out of Table_02's
    catalog, which would be confidently wrong rather than blank.
    """
    def read(rep, _resources):
        raw = (rep or {}).get(field)
        if not isinstance(raw, str):
            return None
        table, _, code = raw.partition("_Course_")
        if table.lower() != table_id or not code:
            return None
        return code.lower() if code.lower() in catalog else None

    return read


# The `Table_02_Course_1C` field is preferred over `/course/vs/0`'s bare `Course_`
# token because it is self-describing — table and cycle together. The one-body
# washer-dryer is why that matters rather than being tidiness: it reports **both**
# resources (washer Table_02_Course_01, dryer Table_03_Course_01), two units whose
# codes coincide and whose names do not, while `/course/vs/0` carries one `Course_01`
# for the pair. The first version of this code read that token, guessed which unit it
# belonged to, and labelled the dry cycle from the washer catalog. The two sources
# agree on all ten dumps carrying both, so preferring the specific one costs nothing.

# The dishwasher has no course-table resource at all and no evidence its codes vary
# the way the washer's and dryer's do, so it reads /course/vs/0 directly.
def _read_dish_cycle(rep, _resources):
    code = _course_code(rep)
    return code.lower() if code and code.lower() in courses.DISHWASHER else None


_MODE_FIELD = {
    "washercourse": ("x.com.samsung.da.st.washerMode", HREF_WASHER_COURSE),
    "dryercourse": ("x.com.samsung.da.st.dryerMode", HREF_DRYER_COURSE),
}


HREF_EDIT_COURSE = "/wm/editcourse/vs/0"


def _hex_pairs(text) -> list[str]:
    """`010A` -> `["01", "0a"]`, or [] for anything that is not whole pairs."""
    text = str(text or "")
    if not text or len(text) % 2 or any(c not in "0123456789abcdefABCDEF" for c in text):
        return []
    return [text[i:i + 2].lower() for i in range(0, len(text), 2)]


def _selectable_cycles(resources: dict) -> list[str]:
    """The cycle codes this unit lists as its own, or [] when it lists none.

    Only `/wm/editcourse/vs/0` is believed. Units without it carry the list inside an
    opaque packed record whose width has to be guessed, and on one dump the guess does
    not settle, which is why cycles were read-only until 2027-01-01. Restricting the
    write to units that say so plainly needs no guess (docs/BACKLOG.md).

    A one-body washer-dryer is refused too: it reports a washer's table and a dryer's,
    with one list and one `Course_` token between them, so a code does not say which
    half it is for.
    """
    if HREF_WASHER_COURSE in resources and HREF_DRYER_COURSE in resources:
        return []
    listed = (resources.get(HREF_EDIT_COURSE) or {}).get("x.com.samsung.da.editCourseList")
    prefix, _, codes = str(listed or "").partition("_")
    return _hex_pairs(codes) if prefix == "EditCourseList" else []


def _write_cycle(value, _rep):
    return ["course", "vs", "0"], {
        "x.com.samsung.da.options": [f"Course_{str(value).upper()}"]}


def _cycle_specs():
    """One spec per confirmed course table, built from the catalog rather than
    listed by hand so that adding a table is a courses.py change.

    The write is confirmed by reading back. On the reference's tracker one owner's
    dryer takes a cycle and starts it, and another's washer acknowledges the same
    write and runs what its panel shows; only the appliance can say which this is.
    """
    for (family, table_id), (capability, catalog) in courses.BY_TABLE.items():
        field, href = _MODE_FIELD[family]
        read = _read_table_cycle(field, family, table_id, catalog)
        yield Spec(capability, href, read, _write_cycle,
                   accepts=_selectable_cycles, confirm=True,
                   exists=lambda rep, resources, _r=read: _r(rep, resources) is not None)


# Offered to washers and dryers alike: which of them binds is decided by the
# resources the appliance reports, and a one-body machine legitimately binds two.
WASH_CYCLE = tuple(_cycle_specs())

# Washes remaining before the appliance recommends a drum clean. Two counters in
# `/course/vs/0`'s options[]: `DrumCleanProposal_<n>` is the recommended interval and
# `WashingTimes_<n>` the count since the last clean, so the difference is what the
# appliance's own app shows.
#
# Clamped at zero, which is the reference's choice and the dumps say why: an air
# dresser reports 58 washes against a 30-cycle interval, so the raw difference is
# -28. "Overdue by 28" and "due now" are the same instruction, and a negative count
# of things remaining reads as a bug.
#
# Present on twelve dumps spanning washers, dryers, a dishwasher and air dressers,
# which is why it is bound on all four rather than to the family it was reported
# against. `DrumCleanLog_` is deliberately not read: the reference bound it, then
# dropped it (#398) after a live dump showed its newest entry moving every 30-90
# seconds on its own, long after any cycle had finished.
_DRUM_PROPOSAL = "DrumCleanProposal"
_DRUM_WASHED = "WashingTimes"


def _read_drum_clean_remaining(rep, _resources):
    proposal = as_int(_course_option(rep, _DRUM_PROPOSAL))
    washed = as_int(_course_option(rep, _DRUM_WASHED))
    if proposal is None or washed is None:
        return None
    return max(proposal - washed, 0)


DRUM_CLEAN = (
    Spec("localthings_drum_clean_remaining", HREF_COURSE, _read_drum_clean_remaining,
         exists=lambda rep, _r: _read_drum_clean_remaining(rep, None) is not None),
)

DISH_CYCLE = (
    Spec("localthings_dish_cycle", HREF_COURSE, _read_dish_cycle,
         exists=lambda rep, _r: _read_dish_cycle(rep, None) is not None),
)

# --- washer ---------------------------------------------------------------

HREF_WASHER = "/washer/vs/0"

# Automatic dispensing. The amount is a token in `/course/vs/0`'s options[], and the
# amounts a unit offers are beside it as `SupportedDetergentLevelCtrl_00010203`. The
# list is zero-padded and the value is not (`DetergentLevelCtrl_2`), so they are
# matched as numbers and the value is written back the way the unit writes it.
#
# `/washer/vs/0` also carries a `detergentLevel`. It disagrees with the token on the one
# report that has both (1 against 2, issue #9) and nothing says what it counts, so it is
# not read.


def _dose_levels(rep, token: str) -> list[str]:
    return _hex_pairs(_course_option(rep, f"Supported{token}"))


def _dose_specs(capability: str, token: str) -> Spec:
    def read(rep, _resources):
        value = str(_course_option(rep, token) or "").zfill(2).lower()
        return value if value in _dose_levels(rep, token) else None

    def write(value, rep):
        levels = _dose_levels(rep, token)
        if value not in levels:
            raise ValueNotAdvertised(value, levels)
        return ["course", "vs", "0"], {
            "x.com.samsung.da.options": [f"{token}_{int(value, 16):X}"]}

    return Spec(capability, HREF_COURSE, read, write,
                exists=lambda rep, _r: bool(_dose_levels(rep, token)))


def _dispenser_switch(capability: str, field: str) -> Spec:
    """On or off, on the boards that keep that apart from the amount. On the others
    an amount of none is the only off there is."""
    return Spec(capability, HREF_WASHER, shared.flag(field),
                shared.write_flag(["washer", "vs", "0"], field),
                exists=lambda rep, _r: field in rep)


DISPENSERS = (
    _dispenser_switch("localthings_auto_detergent", "x.com.samsung.da.autoDetergentEnabled"),
    _dose_specs("localthings_detergent_level", "DetergentLevelCtrl"),
    _dispenser_switch("localthings_auto_softener", "x.com.samsung.da.autoSoftenerEnabled"),
    _dose_specs("localthings_softener_level", "SoftenerLevelCtrl"),
)

WASHER = Registry(
    name="washer",
    device_class="other",
    titles={"en": "Samsung Washer", "ko": "삼성 세탁기"},
    specs=(
        *shared.POWER,
        *shared.UNIVERSAL,
        *shared.OPERATIONAL,
        *shared.LAUNDRY_REMAINING_INDICATOR,
        *shared.CYCLE_CONTROL,
        *shared.WATER_METER,
        *WASH_CYCLE,
        *DISPENSERS,
        *DRUM_CLEAN,
        *shared.SOUND,
        Spec("localthings_wash_temperature", HREF_WASHER,
             shared.text("x.com.samsung.da.waterTemperature")),
        Spec("localthings_spin_speed", HREF_WASHER,
             shared.text("x.com.samsung.da.spinLevel")),
        Spec("localthings_rinse_cycles", HREF_WASHER,
             lambda rep, _r: as_int(rep.get("x.com.samsung.da.rinseCycles"))),
    ),
)

# --- dryer ----------------------------------------------------------------

DRYER = Registry(
    name="dryer",
    device_class="other",
    titles={"en": "Samsung Dryer", "ko": "삼성 건조기"},
    specs=(
        *shared.POWER,
        *shared.UNIVERSAL,
        *shared.OPERATIONAL,
        *shared.LAUNDRY_REMAINING_INDICATOR,
        *shared.CYCLE_CONTROL,
        *WASH_CYCLE,
        *DRUM_CLEAN,
        *shared.SOUND,
        Spec("localthings_dry_level", HREF_WASHER,
             shared.text("x.com.samsung.da.dryLevel")),
        # A dryer has no wash water, and `waterTemperature` on `/washer/vs/0` is
        # where it keeps its heat setting instead — the field name is shared with
        # the washer, the meaning is not. Measured in the reference's corpus: a
        # DVE50A8600 reads `Medium` out of `None ExtraLow Low MediumLow Medium
        # High`, where the washers on the same field read `40` out of `Cold 20 30
        # 40 60 90`. Two different value domains behind one name, which is why
        # this is a capability of its own rather than the washer's reused.
        #
        # Read-only, unlike the reference's select. Its write was confirmed on a
        # DV45K6500EW — the reporter's unit, not one here — and the standing rule
        # is that nothing applying heat becomes writable on somebody else's
        # measurement. docs/BACKLOG.md carries it.
        Spec("localthings_drying_temperature", HREF_WASHER,
             shared.text("x.com.samsung.da.waterTemperature")),
        # A wrinkle-prevention tumble, not a heat control — writable per the
        # reference, which exposes it as a switch.
        Spec("localthings_wrinkle_prevent", HREF_WASHER,
             shared.flag("x.com.samsung.da.wrinklePrevent"),
             shared.write_flag(["washer", "vs", "0"],
                               "x.com.samsung.da.wrinklePrevent")),
    ),
)

# --- dishwasher -----------------------------------------------------------

HREF_DISHWASHER = "/dishwasher/vs/0"

DISHWASHER = Registry(
    name="dishwasher",
    device_class="other",
    titles={"en": "Samsung Dishwasher", "ko": "삼성 식기세척기"},
    specs=(
        *shared.POWER,
        *shared.UNIVERSAL,
        *shared.OPERATIONAL,
        *shared.CYCLE_CONTROL,
        *shared.WATER_METER,
        *DISH_CYCLE,
        *DRUM_CLEAN,
        *shared.SOUND,
        Spec("localthings_sanitize", HREF_DISHWASHER,
             shared.flag("x.com.samsung.da.sanitize"),
             shared.write_flag(["dishwasher", "vs", "0"],
                               "x.com.samsung.da.sanitize")),
        Spec("localthings_heated_dry", HREF_DISHWASHER,
             shared.text("x.com.samsung.da.heatedDry"),
             exists=lambda rep, _r: "x.com.samsung.da.heatedDry" in rep),
    ),
)

# --- refrigerator ---------------------------------------------------------
#
# The fridge has by far the widest surface in the reference — per-compartment
# temperatures and doors on pattern hrefs, ice makers, flex/pantry/beverage zones.
# Only the whole-appliance resources are bound here; per-compartment values need a
# dump to get the href pattern right, and guessing would put wrong temperatures on a
# tile rather than leave a gap.

# Samsung fridges report temperature twice: per-compartment OCF resources
# (/temperature/current/<c>/0, /temperature/desired/<c>/0, each carrying its own
# `range`) and one vendor aggregate (/temperatures/vs/0) that repeats the same
# numbers. Where both exist the per-compartment resources are the live ones and the
# aggregate is second-class — this firmware demonstrably does not keep the aggregate
# current, which is how a door reported through /doors/vs/0 stayed shut forever while
# the same door read through /door/onedoorfreezer/vs/0 worked. So the aggregate is
# used only by units that have nothing else, exactly as the reference does.
#
# OCF compartment segment -> the description used in the vendor aggregate.
_COMPARTMENTS = {"cooler": "Fridge", "freezer": "Freezer"}


def _ocf_current(compartment: str) -> str:
    return f"/temperature/current/{compartment}/0"


def _ocf_desired(compartment: str) -> str:
    return f"/temperature/desired/{compartment}/0"


def has_ocf_temperatures(resources) -> bool:
    """Whether this unit reports per-compartment temperature resources."""
    return any(href.startswith("/temperature/") for href in resources)


def _in_ocf_range(rep: dict):
    """`temperature`, or None when it falls outside the resource's own `range`.

    A convertible cabinet parks 253 in the compartment it is not using — see
    _in_range below for the evidence that this is a marker and not an encoding.

    In the appliance's own unit, because that is what `range` is in.
    """
    value = as_float(rep.get("temperature"))
    bounds = rep.get("range")
    if value is None:
        return None
    if isinstance(bounds, (list, tuple)) and len(bounds) == 2:
        low, high = as_float(bounds[0]), as_float(bounds[1])
        if low is not None and high is not None and not low <= value <= high:
            return None
    return value


def _ocf_reading(rep, _resources):
    """A current temperature, reported even when outside the setpoint range.

    Those bounds describe the setpoints the compartment accepts, not what its sensor
    can read: a cabinet running as kimchi storage reports 2 °C against a freezer
    range of -23..-17, and 2 °C is genuinely its temperature.
    """
    return to_celsius(as_float(rep.get("temperature")), rep.get("units"))


def _ocf_setpoint(rep, _resources):
    return to_celsius(_in_ocf_range(rep), rep.get("units"))


def _ocf_active(rep, resources) -> bool:
    """Whether the compartment is in use, so an idle one is offered nothing.

    Both compartments of a convertible cabinet report the same current temperature,
    because there is one physical compartment. Only the one whose setpoint is
    believable is bound. A Family Hub's is bound from the aggregate instead.
    """
    return _in_ocf_range(rep) is not None and not _is_family_hub(resources)


def _ocf_compartment_in_use(compartment: str):
    """Whether the compartment is in use, judged from its *setpoint* resource.

    A current-temperature resource cannot tell: both compartments of a convertible
    cabinet report the same reading. The sibling /temperature/desired/<c>/0 is what
    carries the idle marker.
    """

    def exists(_rep, resources):
        desired = resources.get(_ocf_desired(compartment))
        return bool(desired) and _in_ocf_range(desired) is not None

    return exists


def _ocf_options(rep, _resources) -> dict:
    bounds = rep.get("range")
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
        return {}
    low, high = as_float(bounds[0]), as_float(bounds[1])
    return _setpoint_slider(low, high, rep.get("units"))


def _setpoint_slider(low, high, unit) -> dict:
    """Slider options for bounds the appliance gave in its own unit."""
    if low is None or high is None:
        return {}
    bounds = {"min": to_celsius(low, unit), "max": to_celsius(high, unit)}
    step = FAHRENHEIT_STEP if is_fahrenheit(unit) else {"step": 1, "decimals": 0}
    return bounds | step


def _write_ocf_setpoint(compartment: str):
    """Write the setpoint on the resource it was read from.

    Deliberately not the vendor aggregate. The reference notes that on some models
    only the vendor path commits and prefers it for that reason, but on this firmware
    the aggregate is the stale copy, and a write whose result is then read back from a
    different resource cannot be confirmed either way. Writing and reading one
    resource makes the outcome visible.

    The body carries only `temperature`; `range` and `units` are the device's to
    report. That also keeps the optimistic local merge honest — the vendor body would
    have replaced the whole items[] array with a single partial entry, briefly
    erasing the other compartment's bounds.
    """
    segments = ["temperature", "desired", compartment, "0"]

    def write(value, rep):
        try:
            target = round(from_celsius(value, rep.get("units")))
        except (TypeError, ValueError):
            return None
        bounds = rep.get("range")
        if isinstance(bounds, (list, tuple)) and len(bounds) == 2:
            low, high = as_float(bounds[0]), as_float(bounds[1])
            if low is not None and high is not None and not low <= target <= high:
                return None
        return segments, {"temperature": target}

    return write


def _fridge_item(rep, compartment: str) -> dict:
    """The vendor items[] entry for a named compartment, or {}."""
    for item in rep.get("x.com.samsung.da.items") or ():
        if not isinstance(item, dict):
            continue
        description = str(item.get("x.com.samsung.da.description") or "")
        if compartment.lower() in description.lower():
            return item
    return {}


def _fridge_temp(rep, compartment: str):
    """Current temperature from the vendor aggregate. See _ocf_reading on why this
    is reported even outside the compartment's setpoint bounds."""
    item = _fridge_item(rep, compartment)
    return to_celsius(as_float(item.get("x.com.samsung.da.current")),
                      item.get("x.com.samsung.da.unit"))


def _in_range(item: dict):
    """The item's `desired`, or None when it is outside the bounds it advertises.

    A convertible cabinet leaves a marker in the idle compartment's `desired`: units
    of the same model in opposite modes report Freezer(desired 253)/Fridge(desired 2)
    when cooling and Freezer(desired -20)/Fridge(desired 253) when freezing, so 253
    marks the compartment not in use. It is not an encoding of -20 °C — the unit
    actually freezing reports -20 there directly.
    """
    value = as_float(item.get("x.com.samsung.da.desired"))
    low = as_float(item.get("x.com.samsung.da.minimum"))
    high = as_float(item.get("x.com.samsung.da.maximum"))
    if value is None:
        return None
    if low is not None and high is not None and not low <= value <= high:
        return None
    return value


def _compartment_active(compartment: str):
    """Whether this unit is using the named compartment, per the vendor aggregate."""

    def exists(rep, resources):
        if has_ocf_temperatures(resources):
            return False       # the per-compartment resources cover it
        item = _fridge_item(rep, compartment)
        return bool(item) and _in_range(item) is not None

    return exists


def _fridge_setpoint(compartment: str):
    def read(rep, _resources):
        item = _fridge_item(rep, compartment)
        return to_celsius(_in_range(item), item.get("x.com.samsung.da.unit"))

    return read


def _fridge_setpoint_options(compartment: str):
    def options(rep, _resources) -> dict:
        item = _fridge_item(rep, compartment)
        low = as_float(item.get("x.com.samsung.da.minimum"))
        high = as_float(item.get("x.com.samsung.da.maximum"))
        return _setpoint_slider(low, high, item.get("x.com.samsung.da.unit"))

    return options


# Item ids follow Samsung's convention, which the reference states and the verified
# units confirm: "0" is the freezer, "1" the fridge/cooler.
_FRIDGE_ITEM_IDS = {"Freezer": "0", "Fridge": "1"}


def _write_fridge_setpoint(compartment: str):
    def write(value, rep):
        item = _fridge_item(rep, compartment)
        low = as_float(item.get("x.com.samsung.da.minimum"))
        high = as_float(item.get("x.com.samsung.da.maximum"))
        try:
            target = round(from_celsius(value, item.get("x.com.samsung.da.unit")))
        except (TypeError, ValueError):
            return None
        if low is not None and high is not None and not low <= target <= high:
            return None
        return (
            ["temperatures", "vs", "0"],
            {"x.com.samsung.da.items": [{
                "x.com.samsung.da.id": _FRIDGE_ITEM_IDS[compartment],
                "x.com.samsung.da.desired": str(target),
            }]},
        )

    return write


# 25K_REF_LCD_FHUB10.0 commits a setpoint only on the aggregate: the per-compartment
# resource answers 2.04 and keeps its old value, and the aggregate refuses an item that
# does not carry all its fields (reference #1113). So both the reading and the write go
# there, matched on the item id because this board names no compartment. Kept to the
# LCD_FHUB boards, which take an owner key: another refrigerator with unnamed items
# (ARF-WW-M64-25) is reached without one, and nothing says its own way fails.
def _is_family_hub(resources) -> bool:
    model = (resources.get("/information/vs/0") or {}).get("x.com.samsung.da.modelNum")
    return "LCD_FHUB" in str(model)


def _family_hub_item(rep, compartment: str) -> dict:
    return next((item for item in rep.get("x.com.samsung.da.items") or ()
                 if isinstance(item, dict) and item.get("x.com.samsung.da.id")
                 == _FRIDGE_ITEM_IDS[compartment]), {})


def _family_hub_setpoint(compartment: str, titles: dict) -> Spec:
    def write(value, rep):
        item = _family_hub_item(rep, compartment)
        target = from_celsius(value, item.get("x.com.samsung.da.unit"))
        wanted = {**item, "x.com.samsung.da.desired": str(round(target))}
        if _in_range(wanted) is None:
            return None
        return ["temperatures", "vs", "0"], {"x.com.samsung.da.items": [wanted]}

    def options(rep, _resources) -> dict:
        item = _family_hub_item(rep, compartment)
        return _setpoint_slider(as_float(item.get("x.com.samsung.da.minimum")),
                                as_float(item.get("x.com.samsung.da.maximum")),
                                item.get("x.com.samsung.da.unit"))

    def read(rep, _resources):
        item = _family_hub_item(rep, compartment)
        return to_celsius(_in_range(item), item.get("x.com.samsung.da.unit"))

    return Spec(
        f"target_temperature.{compartment.lower()}", "/temperatures/vs/0", read, write,
        exists=lambda rep, resources: _is_family_hub(resources)
        and _in_range(_family_hub_item(rep, compartment)) is not None,
        options=options, titles=titles)


# The convertible ("변온") compartment's current function, from /mode/vs/0's modes
# list. That list holds several orthogonal flags — CVN_KIMCHI_STORAGE says the
# compartment *can* store kimchi, CV_NULL is an unused slot — and only the
# MULTIROOM_ member tracks what the user selected. Two units of this model in
# opposite modes established the mapping: the one set to 냉장 reports
# MULTIROOM_COOLER, the one set to 냉동 reports MULTIROOM_FREEZER. The fridge-only
# variant has no `modes` at all, so nothing binds there.
#
# Read-only, and reported as a plain string rather than an enum. Only those two
# values have been observed; the appliance also offers a kimchi setting whose token
# is unknown, and an enum missing it would go blank the moment someone selected it.
# Selecting by prefix rather than position means an unseen value still reads through
# as itself. No write: the reference has no confirmed write for this resource on
# this family either, and switching a cabinet between fridge and freezer is not
# something to fire blind.
_MULTIROOM_PREFIX = "MULTIROOM_"
_MULTIROOM_NAMES = {"COOLER": "Cooler", "FREEZER": "Freezer"}


def _read_convertible_mode(rep, _resources):
    """Which use the convertible compartment is currently in.

    Read-only, and that is a property of the appliance rather than a gap here: the
    owner reports that switching fridge/freezer fails from Samsung's own app too, so
    these units do not accept the change remotely at all. 1.0.1 shipped a writer for
    it and 1.0.2 removed it — see docs/BACKLOG.md for what was measured.

    An unrecognised MULTIROOM_ token is reported title-cased rather than dropped.
    Kimchi is a real third position on both units, and a free-form string can show it
    even though nothing here can read its intensity yet.

    Matched by prefix, not by membership in `x.com.samsung.da.supportedOptions` as
    the reference does. That was checked rather than assumed: a live read of
    `/mode/vs/0` on both units here returns `modes` and **no supportedOptions field
    at all**, so the reference's rule would bind nothing.
    """
    for mode in rep.get("x.com.samsung.da.modes") or ():
        token = str(mode)
        if token.startswith(_MULTIROOM_PREFIX):
            suffix = token[len(_MULTIROOM_PREFIX):]
            return _MULTIROOM_NAMES.get(suffix.upper(), suffix.title())
    return None


# --- kimchi refrigerator --------------------------------------------------
#
# A standalone kimchi refrigerator is an ordinary appliance in Korea, which is
# where this app's users are, and one already routed here on its board token — it
# just read almost nothing. Measured 2026-08-10 against the reference's dumps
# before any of this existed: of 24 capabilities the fridge registry declares, a
# kimchi unit filled 5, and they were the door contact and three power readings.
# No temperature, no mode, no ripening.
#
# Each compartment keeps its own state at `/status/kimchi/<slot>/vs/0`. Two
# layouts are on record and they do not overlap:
#
#     onedoor            TP1X_REF_21K-class, one compartment
#     top/middle/bottom  TP2X_REF_20K-class, three
#
# So a spec per slot, each gated on its own href by `Spec.applies`, gives every
# unit exactly the compartments it reports and needs no new machinery — the
# reference reaches the same place with an href-prefix pattern because Home
# Assistant builds entities dynamically, while Homey wants a declared capability
# per compartment anyway.
_KIMCHI_SLOTS = (
    ("onedoor", {"en": "Kimchi", "ko": "김치실"}),
    ("top", {"en": "Top", "ko": "상칸"}),
    ("middle", {"en": "Middle", "ko": "중칸"}),
    ("bottom", {"en": "Bottom", "ko": "하칸"}),
)

_KIMCHI_MODE = "x.com.samsung.da.currentMode"
_KIMCHI_SUPPORTED = "x.com.samsung.da.supportMode"


def _kimchi_href(slot: str) -> str:
    return f"/status/kimchi/{slot}/vs/0"


def _write_kimchi_mode(slot: str):
    """Gated on the compartment's own `supportMode`, which is per compartment and
    genuinely differs: the three-compartment unit's top slot offers freezer modes
    its middle and bottom slots do not. A capability declared in the manifest has
    to be the union of every board's vocabulary, so without this gate the picker
    would offer each compartment modes it will silently drop.

    **The write itself is unverified** — there is no kimchi refrigerator here, and
    the reference marks its own write path unconfirmed too. It ships because this
    module's rule is to follow the reference's judgments, and because the gate
    above is the same protection the reference has. If a report says a mode change
    does nothing, this is the first thing to suspect and `docs/BACKLOG.md` has the
    reopening note.
    """
    def write(value, rep):
        if value not in (rep.get(_KIMCHI_SUPPORTED) or ()):
            return None
        return ["status", "kimchi", slot, "vs", "0"], {_KIMCHI_MODE: str(value)}

    return write


def _kimchi_specs():
    for slot, titles in _KIMCHI_SLOTS:
        href = _kimchi_href(slot)
        # The one-door layout takes the bare capability: there is nothing to tell
        # it apart from, and a lone tile labelled "Kimchi — Kimchi" reads badly.
        suffix = "" if slot == "onedoor" else f".{slot}"
        instance = None if slot == "onedoor" else titles
        yield Spec(
            f"localthings_kimchi_mode{suffix}", href,
            shared.text(_KIMCHI_MODE), _write_kimchi_mode(slot),
            titles=instance,
        )
        yield Spec(
            f"localthings_kimchi_ripening{suffix}", href,
            shared.text("x.com.samsung.da.ripeStatus"),
            titles=instance,
        )
        # Left as a bare number. `ripeStatus` reads Off on all four compartments
        # on record, so no dump has ever carried a running timer and the unit is
        # unconfirmed — minutes and hours are both plausible and naming one would
        # be the guess this repo keeps paying for.
        yield Spec(
            f"localthings_kimchi_ripening_remaining{suffix}", href,
            lambda rep, _r: as_int(rep.get("x.com.samsung.da.ripeRemaintime")),
            titles=instance,
        )
        yield Spec(
            f"localthings_kimchi_rack_count{suffix}", href,
            lambda rep, _r: as_int(rep.get("x.com.samsung.da.rackCount")),
            titles=instance,
        )


KIMCHI = tuple(_kimchi_specs())


# AI Energy Mode, `/energy/ailevel/vs/0`. Of this house's three refrigerators only
# the fridge-only unit reports it, with `aiLevel "1"` and `supportedAiLevel ["1"]`
# — one level, so it is a plain on/off rather than a strength.
#
# **Read-only, and now measured rather than assumed.** The reference writes
# `aiLevel` directly and reads `"0"` as off. Tested on this unit 2026-11-06 with
# the owner's permission: writing `{"aiLevel": "0"}` comes back `{"aiLevel": "0"}`
# with no rejection flag, and the resource still reads `"1"` immediately after and
# twenty seconds later. The appliance acknowledged a change it did not make.
#
# The likely reason is in the same rep: `supportedAiLevel` is `["1"]` alone, so
# `"0"` is not a value this board offers and the mode may simply not be switchable
# here. Either way a writable control would have reported success while changing
# nothing — the exact failure the induction cooktop's power toggle shipped as.
def _ai_energy_on(rep, _resources):
    level = rep.get("aiLevel")
    if level is None or str(level).strip() == "":
        return None
    return str(level).strip() != "0"


def _has_ai_level(rep, _resources) -> bool:
    return "aiLevel" in rep


def _ice_maker(number: int, name: str) -> Spec:
    """One of the makers behind the switch above, for a unit that lists them apart."""
    state = "x.com.samsung.da.iceMaker.state"
    return Spec(f"localthings_ice_maker_{number}", f"/icemaker/{name}/vs/0",
                shared.flag(state),
                shared.write_flag(["icemaker", name, "vs", "0"], state),
                # A unit that rejoined Wi-Fi left `state` out and kept the other
                # (reference #876). The switch stays, with its last value.
                exists=lambda rep, _r: state in rep
                or "x.com.samsung.da.iceMaker.iceMakingStatus" in rep)


REFRIGERATOR = Registry(
    name="refrigerator",
    device_class="other",
    titles={"en": "Samsung Refrigerator", "ko": "삼성 냉장고"},
    specs=(
        Spec("localthings_ai_energy_mode", "/energy/ailevel/vs/0",
             _ai_energy_on, exists=_has_ai_level),
        *shared.POWER,
        *shared.UNIVERSAL,
        *shared.WATER_FILTER,
        *shared.DOORS,
        *shared.COMPARTMENT_DOORS,
        *shared.SOUND,
        *KIMCHI,
        Spec("localthings_rapid_fridge", "/refrigeration/vs/0",
             shared.flag("x.com.samsung.da.rapidFridge"),
             shared.write_flag(["refrigeration", "vs", "0"],
                               "x.com.samsung.da.rapidFridge"),
             exists=lambda rep, _r: "x.com.samsung.da.rapidFridge" in rep),
        # Absent on the fridge-only variant, which carries /refrigeration/vs/0 for
        # rapidFridge alone — an ungated switch there wrote a field the appliance
        # does not have.
        Spec("localthings_rapid_freeze", "/refrigeration/vs/0",
             shared.flag("x.com.samsung.da.rapidFreezing"),
             shared.write_flag(["refrigeration", "vs", "0"],
                               "x.com.samsung.da.rapidFreezing"),
             exists=lambda rep, _r: "x.com.samsung.da.rapidFreezing" in rep),
        Spec("localthings_ice_maker", "/icemaker/status/vs/0",
             shared.flag("x.com.samsung.da.iceMaker"),
             shared.write_flag(["icemaker", "status", "vs", "0"],
                               "x.com.samsung.da.iceMaker")),
        *(_ice_maker(number, name) for number, name in ((1, "one"), (2, "two"))),
        # The door that opens itself when touched or asked. `On` lets it; it does not
        # open anything. Gated on the field because the resource is on units without
        # the feature too — all three refrigerators here report it holding only
        # `ado.soundcontrol` — and an ungated switch wrote to nothing.
        Spec("localthings_auto_door", "/status/lock/vs/0",
             shared.flag("x.com.samsung.da.ado.devicecontrol"),
             shared.write_flag(["status", "lock", "vs", "0"],
                               "x.com.samsung.da.ado.devicecontrol"),
             exists=lambda rep, _r: "x.com.samsung.da.ado.devicecontrol" in rep),
        Spec("localthings_autofill", "/autofill/vs/0",
             shared.flag("x.com.samsung.da.autofill"),
             shared.write_flag(["autofill", "vs", "0"],
                               "x.com.samsung.da.autofill")),
        Spec("localthings_cabinet_light", "/cabinet/light/total/vs/0",
             shared.flag("x.com.samsung.da.lightControl"),
             shared.write_flag(["cabinet", "light", "total", "vs", "0"],
                               "x.com.samsung.da.lightControl")),
        Spec("localthings_sabbath", "/sabbath/vs/0",
             shared.flag("x.com.samsung.da.sabbathMode"),
             shared.write_flag(["sabbath", "vs", "0"],
                               "x.com.samsung.da.sabbathMode")),
        Spec("localthings_welcome_light", "/proximity/vs/0",
             shared.flag("status"),
             shared.write_flag(["proximity", "vs", "0"], "status")),
        # Freezer/fridge temperatures on boards that report the vendor array.
        # Gated on the compartment actually being in that array: the same model
        # ships as a fridge-only variant whose items[] carries the Fridge entry
        # alone, and an ungated spec gave it a freezer thermometer that could only
        # ever be blank.
        # Per-compartment resources first — the live copy on hardware that has them.
        Spec("measure_temperature.fridge", _ocf_current("cooler"), _ocf_reading,
             exists=_ocf_compartment_in_use("cooler"),
             titles={"en": "Fridge", "ko": "냉장실"}),
        Spec("measure_temperature.freezer", _ocf_current("freezer"), _ocf_reading,
             exists=_ocf_compartment_in_use("freezer"),
             titles={"en": "Freezer", "ko": "냉동실"}),
        Spec("target_temperature.fridge", _ocf_desired("cooler"),
             _ocf_setpoint, _write_ocf_setpoint("cooler"),
             exists=_ocf_active, options=_ocf_options,
             titles={"en": "Fridge", "ko": "냉장실"}),
        Spec("target_temperature.freezer", _ocf_desired("freezer"),
             _ocf_setpoint, _write_ocf_setpoint("freezer"),
             exists=_ocf_active, options=_ocf_options,
             titles={"en": "Freezer", "ko": "냉동실"}),
        _family_hub_setpoint("Fridge", {"en": "Fridge", "ko": "냉장실"}),
        _family_hub_setpoint("Freezer", {"en": "Freezer", "ko": "냉동실"}),
        # The vendor aggregate, for units that report nothing more precise. Gated on
        # the per-compartment resources being absent so the two never both bind.
        Spec("measure_temperature.freezer", "/temperatures/vs/0",
             lambda rep, _r: _fridge_temp(rep, "Freezer"),
             exists=_compartment_active("Freezer"),
             titles={"en": "Freezer", "ko": "냉동실"}),
        Spec("measure_temperature.fridge", "/temperatures/vs/0",
             lambda rep, _r: _fridge_temp(rep, "Fridge"),
             exists=_compartment_active("Fridge"),
             titles={"en": "Fridge", "ko": "냉장실"}),
        Spec("target_temperature.freezer", "/temperatures/vs/0",
             _fridge_setpoint("Freezer"), _write_fridge_setpoint("Freezer"),
             exists=_compartment_active("Freezer"),
             titles={"en": "Freezer", "ko": "냉동실"},
             options=_fridge_setpoint_options("Freezer")),
        Spec("target_temperature.fridge", "/temperatures/vs/0",
             _fridge_setpoint("Fridge"), _write_fridge_setpoint("Fridge"),
             exists=_compartment_active("Fridge"),
             titles={"en": "Fridge", "ko": "냉장실"},
             options=_fridge_setpoint_options("Fridge")),
        Spec("localthings_convertible_mode", "/mode/vs/0", _read_convertible_mode,
             exists=lambda rep, _r: _read_convertible_mode(rep, _r) is not None),
    ),
)


# --- air purifier ---------------------------------------------------------
#
# **Fan speed lives in a different resource on each board generation**, and this
# app bound none of the three. A user reported being able to switch the purifier
# on and off but not change its speed, and that is exactly what the mapping did:
# the only fan reading declared was `speedLevel` on the vendor `/airflow/vs/0`,
# which one of the reference's six purifier dumps reports — and it is read-only.
# Five of six boards therefore had no fan control at all.
#
# `speedLevel` is also the one field the reference deliberately does **not** use
# for this: measured on two units in the same round it collided Low with Medium on
# one and sat at 0 on the other. It is **no longer bound at all**. Keeping it as a
# read-only reading alongside a now-writable capability would put a control on the
# tile that silently does nothing wherever that path won, and it could never win
# anyway — no dump in the corpus carries `/airflow/vs/0` without `/airflow/0`.
#
# The three real paths, all named presets rather than a ladder of speeds:
#
#   /mode/vs/0 top-level modes     TP1X_DA-AC-AIR boards. `modes` is a one-element
#                                  list, values self-describing (Smart/Max/Mid/…)
#   /wind/strength/vs/0            AVT-WW and A-VTWW boards. `modes` is a bare
#                                  string of numeric codes ("87"); the names are
#                                  in a parallel `modesName` array
#   /airflow/0 `speed`             ARTIK051_TVTL. 0-4, confirmed upstream against
#                                  two units sampled 60-90s apart per setting
#
# The first two are folded into one picker. Their values are normalised to a
# lower-case key so a single capability covers both spellings — the same preset
# arrives as "SMART" from one board and "Smart" from another — and each write
# translates the key back into whatever that board advertises, gated on its own
# supportedModes so a value it never offered is refused by name rather than sent
# and silently dropped.

HREF_WIND_STRENGTH = "/wind/strength/vs/0"
FIELD_MODES = "x.com.samsung.da.modes"
FIELD_SUPPORTED_MODES = "x.com.samsung.da.supportedModes"
FIELD_MODES_NAME = "x.com.samsung.da.modesName"


def _fan_mode_key(name) -> str | None:
    """Normalise a board's own spelling to the capability's value."""
    if not isinstance(name, str) or not name.strip():
        return None
    key = name.strip().lower().replace("_", "").replace("-", "").replace(" ", "")
    return key or None


def _top_level_modes(rep) -> list:
    supported = rep.get(FIELD_SUPPORTED_MODES)
    return list(supported) if isinstance(supported, list) else []


def _has_top_level_modes(rep, _resources) -> bool:
    return bool(_top_level_modes(rep))


def _read_mode_fan(rep, _resources):
    modes = rep.get(FIELD_MODES)
    if isinstance(modes, (list, tuple)):
        modes = modes[0] if modes else None
    return _fan_mode_key(modes)


def _write_mode_fan(value, rep):
    """Key -> the board's own spelling, refused when it does not offer it."""
    for candidate in _top_level_modes(rep or {}):
        if _fan_mode_key(candidate) == value:
            return ["mode", "vs", "0"], {FIELD_MODES: [candidate]}
    raise ValueNotAdvertised(value, _top_level_modes(rep or {}))


def _wind_strength_pairs(rep) -> list[tuple[str, str]]:
    """(code, name) pairs. The two arrays correspond by index — that is the only
    thing tying a code to a name, since the codes are opaque."""
    codes = rep.get(FIELD_SUPPORTED_MODES)
    names = rep.get(FIELD_MODES_NAME)
    if not isinstance(codes, list) or not isinstance(names, list):
        return []
    return [(str(c), str(n)) for c, n in zip(codes, names, strict=False)]


def _has_wind_strength(rep, _resources) -> bool:
    return bool(_wind_strength_pairs(rep))


def _read_wind_strength_fan(rep, _resources):
    current = rep.get(FIELD_MODES)
    if current is None:
        return None
    current = str(current)
    for code, name in _wind_strength_pairs(rep):
        if code == current:
            return _fan_mode_key(name)
    return None


def _write_wind_strength_fan(value, rep):
    pairs = _wind_strength_pairs(rep or {})
    for code, name in pairs:
        if _fan_mode_key(name) == value:
            return ["wind", "strength", "vs", "0"], {FIELD_MODES: code}
    raise ValueNotAdvertised(value, [n for _, n in pairs])


def _read_airflow_speed(rep, _resources):
    return as_int(rep.get("speed"))


def _write_airflow_speed(value, _rep):
    return ["airflow", "0"], {"speed": as_int(value)}


def _has_airflow_speed(rep, _resources) -> bool:
    return "speed" in rep


AIR_PURIFIER = Registry(
    name="air_purifier",
    device_class="fan",
    titles={"en": "Samsung Air Purifier", "ko": "삼성 공기청정기"},
    specs=(
        *shared.POWER,
        *shared.UNIVERSAL,
        *shared.SOUND,
        Spec("localthings_display_light", "/display/vs/0", shared.flag("mode"),
             shared.write_flag(["display", "vs", "0"], "mode")),
        Spec("localthings_filter_usage.hepa", "/filter/hepafilter/vs/0",
             shared._filter_percent, titles={"en": "HEPA filter", "ko": "HEPA 필터"}),
        Spec("localthings_alarm_filter.hepa", "/filter/hepafilter/vs/0",
             shared.read_filter_alarm,
             titles={"en": "HEPA filter", "ko": "HEPA 필터"}),
        Spec("localthings_pet_filter", "/petfilteractivation/vs/0",
             shared.flag("status"),
             shared.write_flag(["petfilteractivation", "vs", "0"], "status")),
        # The two named-preset paths, folded into one picker.
        Spec("localthings_purifier_fan_mode", "/mode/vs/0",
             _read_mode_fan, _write_mode_fan, exists=_has_top_level_modes),
        Spec("localthings_purifier_fan_mode", HREF_WIND_STRENGTH,
             _read_wind_strength_fan, _write_wind_strength_fan,
             exists=_has_wind_strength),
        # The numeric path, 0-4.
        Spec("localthings_fan_speed_level", "/airflow/0",
             _read_airflow_speed, _write_airflow_speed, exists=_has_airflow_speed),

        Spec("localthings_air_quality", "/sensors/vs/0",
             lambda rep, _r: _sensor(rep, "CleanLevel"),
             exists=shared.has_sensor_type("CleanLevel")),
        Spec("measure_pm25", "/sensors/vs/0", lambda rep, _r: _sensor(rep, "FineDust"),
             exists=shared.has_sensor_type("FineDust")),
        Spec("localthings_dust_pm10", "/sensors/vs/0",
             lambda rep, _r: _sensor(rep, "Dust"),
             exists=shared.has_sensor_type("Dust")),
        Spec("localthings_dust_pm1", "/sensors/vs/0",
             lambda rep, _r: _sensor(rep, "SuperFineDust"),
             exists=shared.has_sensor_type("SuperFineDust")),
        # CO2, which some purifiers carry and none of the four dumps does — added
        # when the reference took a reporter's word for it (its #387/#390). Same
        # reader the air monitor already uses, so there is nothing family-specific
        # being guessed.
        #
        # This comment used to claim a board without a CO2 entry "reads None and
        # never gets the tile". The first half was true and the second was not:
        # `None` only means leave the value alone, and with no `exists` gate the
        # capability was bound on every purifier reporting /sensors/vs/0 and sat
        # blank forever. The gate below is what actually makes the claim true, and
        # it retired this spec's ALLOWED_BLANK entry (2026-09-12).
        Spec("measure_co2", "/sensors/vs/0", lambda rep, _r: _sensor(rep, "CO2"),
             exists=shared.has_sensor_type("CO2")),
        # Periodic air-quality sensing, the same four read-only fields the hood
        # binds. Added when the reference took this resource up on the purifier
        # (its #268), which retired the reason we had for skipping it here — see
        # the note beside the hood's copy.
        #
        # Three of the reference's four purifier dumps report it and all three
        # populate every field below; air_purifier_device.json does not host the
        # resource at all, which is the ordinary case an absent href handles.
        #
        # Read-only, unlike the reference's version. It made the activation flag
        # and the sensing action writable, but says outright that the writes were
        # exercised on AVT-WW-TP1-23 hardware and that "the other two families get
        # the same writes on field-shape grounds only" — and nobody here owns any
        # purifier to check against. An acknowledgement is not evidence, so the
        # write stays out until someone has one. docs/BACKLOG.md carries it.
        Spec("localthings_air_sensing", "/airlevelcheck/vs/0",
             shared.flag("x.com.samsung.da.periodicSensingActivationState")),
        Spec("localthings_air_sensing_state", "/airlevelcheck/vs/0",
             shared.text("x.com.samsung.da.sensingState")),
        Spec("localthings_air_sensing_level", "/airlevelcheck/vs/0",
             shared.text("x.com.samsung.da.lastSensingLevel")),
        Spec("localthings_air_sensing_action", "/airlevelcheck/vs/0",
             shared.text("x.com.samsung.da.autoExeState")),
    ),
)


def _sensor(rep, sensor_type: str):
    """A reading from /sensors/vs/0, which keys by `type` and wraps values in a
    single-element list."""
    for item in rep.get("x.com.samsung.da.items") or ():
        if not isinstance(item, dict):
            continue
        if str(item.get("x.com.samsung.da.type")) != sensor_type:
            continue
        value = item.get("x.com.samsung.da.value")
        if isinstance(value, list):
            value = value[0] if value else None
        return as_float(value)
    return None


# --- dehumidifier ---------------------------------------------------------

DEHUMIDIFIER = Registry(
    name="dehumidifier",
    device_class="other",
    titles={"en": "Samsung Dehumidifier", "ko": "삼성 제습기"},
    specs=(
        *shared.POWER,
        *shared.UNIVERSAL,
        Spec("measure_humidity", "/humidity/vs/0",
             lambda rep, _r: as_float(rep.get("x.com.samsung.da.humidity")) or None),
        Spec("localthings_target_humidity", "/humidity/vs/0",
             lambda rep, _r: as_float(rep.get("x.com.samsung.da.desiredHumidity")),
             lambda value, _rep: (
                 ["humidity", "vs", "0"],
                 {"x.com.samsung.da.desiredHumidity": str(round(float(value)))},
             )),
        Spec("localthings_filter_usage", "/filter/airdustfilter/vs/0",
             shared._filter_percent),
        Spec("localthings_alarm_filter", "/filter/airdustfilter/vs/0",
             shared.read_filter_alarm),
        # The TP1X_DA_AC_DHM_01001_0000 revision reports the air purifier's screen
        # toggle on the identical href and shape, so the same spec covers it — the
        # reference reached this by the same route (its issues #271/#231). Gated by
        # resource presence like everything else, so a revision without the screen
        # simply does not get the control.
        Spec("localthings_display_light", "/display/vs/0", shared.flag("mode"),
             shared.write_flag(["display", "vs", "0"], "mode")),
        # Ambient light in the water tank on that same revision. On/off is a plain
        # status field; the colour and brightness selects the reference also exposes
        # are not ported, because their values come from the device's own
        # colorSupportedList/modeSupportedList and Homey needs an enum's values
        # declared statically in the manifest — with no dump of ours to read them
        # from, they would be invented. docs/BACKLOG.md.
        Spec("localthings_watertank_light", "/watertank/lighting/vs/0",
             shared.flag("status"),
             shared.write_flag(["watertank", "lighting", "vs", "0"], "status")),
        # Read-only and a plain string on purpose: the two dumps that carry this
        # field disagree (On vs Off) so it is live rather than constant, but whether
        # it means the tank is full or merely that the chime is enabled is not
        # established. A real WaterTankFull condition already surfaces through
        # localthings_alarm_code, so guessing this into an alarm would risk a second,
        # wrong one.
        Spec("localthings_watertank_alarm_status", "/watertank/lighting/vs/0",
             shared.text("waterfullAlarmStatus")),
    ),
)

# --- oven, range, microwave ----------------------------------------------
#
# Heat controls are read-only throughout, for the reason the reference gives for
# cooktops: an automation must not start a heating appliance. The setpoint and mode
# are reported, not settable.

HREF_OVEN = "/oven/vs/0"


def _oven_temperature(field: str):
    """One temperature from `/temperatures/vs/0`'s items[], in °C.

    Two things had to be fixed here at once. The values are not fields on
    `/oven/vs/0` — that resource carries only `state`, `recipe` and, on a microwave,
    `powerLevel`; the temperatures live in an items[] array on their own resource,
    exactly like the fridge's aggregate.

    And the unit is the appliance's choice: the reference's range dump reports
    `Fahrenheit` with a current of 175. Its entities carry the device's own unit, but
    Homey's `measure_temperature` is Celsius-only, so it has to be **converted** here
    rather than labelled — publishing 175 would show an oven at 175 °C while it sat
    at 79 °C.

    0 is treated as not-reporting on both fields. Every idle dump reads 0, no house
    has a 0 °C oven cavity, and on a Fahrenheit board a literal 0 would convert to
    -17.8 °C — a sentinel published as a measurement is how the range hood shipped
    broken.

    **An idle range does not report 0, though — it parks `current` at Bake's own
    minimum**, 175 °F on every Fahrenheit range dump and 80 °C on the Celsius one.
    That is not a cavity reading either, so `current` additionally reads nothing
    while the oven is idle and sits at or below that floor. Adopted from the
    reference on 2026-09-12.

    Both halves of the idle test are load-bearing, and they are what stop the rule
    from eating real readings:

    - **The setpoint must be absent.** A cool-down after a bake has `desired` at 0
      and `current` still falling through the floor — that is a genuine measurement
      and it survives, because the unit is idle but the value is above the floor
      only until it is not. The floor comparison alone would silence the tail of
      every cool-down.
    - **The floor is compared in the appliance's own unit**, before conversion. A
      KeepWarm cook *at* exactly 175 °F has a setpoint, so it is not idle, and it
      reads.
    """
    # Bake's minimum per unit, which is what an idle range parks `current` at.
    # Keyed by the appliance's own unit letter because the comparison happens
    # before conversion.
    idle_floor = {"f": 175.0, "c": 80.0}

    def read(rep, _resources):
        items = rep.get("x.com.samsung.da.items")
        if not isinstance(items, list) or not items:
            return None
        item = items[0]
        if not isinstance(item, dict):
            return None
        value = as_float(item.get(field))
        if value is None or value == 0:
            return None
        unit = str(item.get("x.com.samsung.da.unit") or "C").strip().lower()
        if field.endswith("current"):
            setpoint = as_float(item.get("x.com.samsung.da.desired"))
            idle = setpoint is None or setpoint == 0
            if idle and value <= idle_floor.get(unit[:1], 0.0):
                return None
        if unit.startswith("f"):
            return round((value - 32) * 5 / 9, 1)
        return value

    return read


def _oven_mode(rep, _resources):
    """`modes` is a list of one on every dump; the mode itself is the entry."""
    modes = rep.get("x.com.samsung.da.modes")
    if isinstance(modes, list):
        modes = modes[0] if modes else None
    return None if modes is None else str(modes)


def _oven_specs():
    return (
        # `operationState` and `mode` are not fields this family reports. The state is
        # `x.com.samsung.da.state` on /oven/vs/0, and the mode is a list on
        # /mode/vs/0 — so all four of these read nothing on all seven of the
        # reference's oven, range and microwave dumps before this.
        Spec("localthings_operation_state", HREF_OVEN,
             shared.text("x.com.samsung.da.state")),
        Spec("localthings_oven_mode", "/mode/vs/0", _oven_mode),
        Spec("measure_temperature.cavity", "/temperatures/vs/0",
             _oven_temperature("x.com.samsung.da.current"),
             titles={"en": "Cavity", "ko": "내부"}),
        Spec("localthings_target_temperature_readonly", "/temperatures/vs/0",
             _oven_temperature("x.com.samsung.da.desired"),
             titles={"en": "Set temperature", "ko": "설정 온도"}),
        # `/doors/vs/0`, plural, carrying an items[] array — the shape the fridge
        # already reads. It was written here as `/door/vs/0` with a bare `openState`,
        # which is a resource none of the reference's oven, microwave or range dumps
        # reports, so the door was bound and permanently blank on all three.
        Spec("alarm_contact", "/doors/vs/0", shared.read_any_door_open),
    )


OVEN = Registry(
    name="oven", device_class="other",
    titles={"en": "Samsung Oven", "ko": "삼성 오븐"},
    specs=(*shared.POWER, *shared.UNIVERSAL, *shared.OPERATIONAL,
             *shared.CYCLE_STOP_ONLY, *_oven_specs()),
)

# --- microwave, DAWIT 3.0 generation --------------------------------------
#
# A `TP1X_DA-KS-MICROWAVE-0102X` combi board (reference #433, model `OT80H30-/AA0`)
# answers **none** of the hrefs `_oven_specs()` binds — no `/oven/vs/0`, `/mode/vs/0`,
# `/temperatures/vs/0`, `/doors/vs/0` or `/operational/state/vs/0`. Before this it
# bound four capabilities on its whole dump: an alarm code, two energy readings and
# the firmware flag. Everything that makes it a microwave read nothing.
#
# The cavity is one flat `/oven/status/vs/0` resource instead, and the built-in vent
# hood is `/hood/status/vs/0`. Note the shape change as well as the paths: these
# carry **bare field names and nested objects** (`door.state`, `mode.name`,
# `time.remaining`), not the `x.com.samsung.da.*` flat fields every older board uses.
#
# Declared *alongside* the older specs rather than replacing them, which costs
# nothing: each generation's resources are absent on the other, so `Spec.applies`
# binds whichever one the unit actually reports, and `Registry.spec_for` already
# prefers the form that applies.
#
# **Read-only, deliberately.** `/oven/spec/vs/0` advertises
# `remoteControlProperty: ["set"]` per mode and the hood spec lists its full fan and
# lamp vocabularies, which is exactly the kind of evidence that is not a write
# contract — the induction cooktop advertised three remote features and answers 4.05
# to every write. Fan speed and lamp are left unbound rather than bound to a setable
# capability that might do nothing: a control that silently fails is worse than an
# absent one. See docs/BACKLOG.md for what would settle it.
HREF_MW2_STATUS = "/oven/status/vs/0"
HREF_MW2_HOOD = "/hood/status/vs/0"


def _mw2_nested(field: str, key: str):
    """One key out of a nested object on this generation's resources."""

    def read(rep, _resources):
        obj = rep.get(field)
        if not isinstance(obj, dict):
            return None
        value = obj.get(key)
        return None if value in (None, "") else value

    return read


def _mw2_flag(field: str, on: str = "on"):
    def read(rep, _resources):
        value = rep.get(field)
        return None if value in (None, "") else str(value).strip().lower() == on

    return read


def _mw2_door_open(rep, _resources):
    state = _mw2_nested("door", "state")(rep, None)
    return None if state is None else str(state).strip().lower() == "open"


def _mw2_remaining_minutes(rep, _resources):
    """`time.remaining` is in **seconds** on this board — the mode spec bounds cook
    time at 1..6039, which is a hundred minutes, not a hundred hours. The shared
    reading this capability otherwise comes from is in minutes, so it is converted
    here rather than published in the appliance's unit."""
    seconds = as_int(_mw2_nested("time", "remaining")(rep, None))
    return None if seconds is None else round(seconds / 60)


def _mw2_filter_alarm(rep, _resources):
    """Any filter on the vent hood asking to be cleaned. One entry, a grease filter,
    on the only dump — read as a list anyway because the spec resource declares a
    `filterList`, so a board with two would otherwise report only the first."""
    filters = rep.get("filter")
    if not isinstance(filters, list) or not filters:
        return None
    seen = False
    for entry in filters:
        if not isinstance(entry, dict) or "alarm" not in entry:
            continue
        seen = True
        if str(entry.get("alarm")).strip().lower() not in ("off", "", "none"):
            return True
    return False if seen else None


HREF_MW2_SETTINGS = "/oven/settings/status/vs/0"


def _mw2_cavity_unit(rep) -> str:
    temperature = rep.get("temperature")
    unit = temperature.get("unit") if isinstance(temperature, dict) else None
    return str(unit or "celsius").strip().lower()[:1]


def _mw2_setpoint(rep):
    """`temperature.target`, with 0 meaning no setpoint.

    The same rule `_oven_temperature` applies to the older generation's
    `desired`: every idle dump reads 0, and an oven set to 0 degrees is not a
    thing any of these boards can express.
    """
    temperature = rep.get("temperature")
    if not isinstance(temperature, dict):
        return None
    value = as_float(temperature.get("target"))
    if value is None or value == 0:
        return None
    return round((value - 32) * 5 / 9, 1) if _mw2_cavity_unit(rep) == "f" else value


def _mw2_cavity(rep, _resources):
    """`temperature.current`, with the idle floor taken out.

    Same two-part test as `_oven_temperature`, against the same floors and for
    the same reason: the OS70H30E range sits at 175 °F while Ready, which is
    Bake's own minimum rather than a reading of the cavity. The setpoint has to
    be absent *and* the value at or below the floor, so the tail of a cool-down
    survives and a KeepWarm cook at exactly 175 °F is not silenced.
    """
    temperature = rep.get("temperature")
    if not isinstance(temperature, dict):
        return None
    value = as_float(temperature.get("current"))
    if value is None or value == 0:
        return None
    unit = _mw2_cavity_unit(rep)
    if _mw2_setpoint(rep) is None and value <= {"f": 175.0, "c": 80.0}.get(unit, 0.0):
        return None
    return round((value - 32) * 5 / 9, 1) if unit == "f" else value


def _mw2_reports(field: str):
    return lambda rep, _resources: field in rep


def _microwave_gen2_specs():
    return (
        Spec("localthings_operation_state", HREF_MW2_STATUS,
             lambda rep, _r: rep.get("operation") or None),
        Spec("localthings_oven_mode", HREF_MW2_STATUS, _mw2_nested("mode", "name")),
        Spec("localthings_child_lock_state", HREF_MW2_STATUS, _mw2_flag("childLock")),
        Spec("alarm_contact", HREF_MW2_STATUS, _mw2_door_open),
        Spec("localthings_remaining_minutes", HREF_MW2_STATUS, _mw2_remaining_minutes),
        # The cavity pair. Declared after `_oven_specs()` in every registry that
        # takes both, so on a board serving `/temperatures/vs/0` as well the OCF
        # form still wins — `Registry.spec_for` returns the first spec that
        # applies, and no dump in the corpus carries both anyway.
        Spec("measure_temperature.cavity", HREF_MW2_STATUS, _mw2_cavity,
             exists=_mw2_reports("temperature"),
             titles={"en": "Cavity", "ko": "내부"}),
        Spec("localthings_target_temperature_readonly", HREF_MW2_STATUS,
             lambda rep, _r: _mw2_setpoint(rep),
             exists=_mw2_reports("temperature"),
             titles={"en": "Set temperature", "ko": "설정 온도"}),
        Spec("localthings_oven_lamp", HREF_MW2_STATUS, _mw2_flag("lamp"),
             exists=_mw2_reports("lamp")),
        Spec("localthings_smart_control", HREF_MW2_STATUS, _mw2_flag("smartControl"),
             exists=_mw2_reports("smartControl")),
        # The panel settings resource. Read-only like the rest of this
        # generation: `availableSettingList` names these as settings, which is a
        # list of features and not a write contract — the induction cooktop
        # advertised three remote features and answers 4.05 to every write.
        Spec("localthings_beep", HREF_MW2_SETTINGS, _mw2_flag("beepSound"),
             exists=_mw2_reports("beepSound")),
        Spec("localthings_display_time_sync", HREF_MW2_SETTINGS,
             _mw2_flag("displayTimeAutoSync"),
             exists=_mw2_reports("displayTimeAutoSync")),
        Spec("localthings_energy_saving", HREF_MW2_SETTINGS,
             _mw2_flag("12HourEnergySaving"),
             exists=_mw2_reports("12HourEnergySaving")),
        Spec("localthings_alarm_filter", HREF_MW2_HOOD, _mw2_filter_alarm,
             titles={"en": "Grease filter", "ko": "기름 필터"}),
    )


MICROWAVE = Registry(
    name="microwave", device_class="other",
    titles={"en": "Samsung Microwave", "ko": "삼성 전자레인지"},
    specs=(*shared.POWER, *shared.UNIVERSAL, *shared.OPERATIONAL,
             *shared.CYCLE_STOP_ONLY, *_oven_specs(), *_microwave_gen2_specs()),
)

# --- the range's lit-burner bitmask ---------------------------------------
#
# `/cooktopmonitoring/vs/0`'s `cooktopMonitoring` is a bitmask of lit burners, one
# bit per knob. The reference verified the bit order on a gas NX60T8311SS/AA by
# lighting each burner alone and reading the resource live, and found the value
# unaffected by flame level.
#
# **Only decoded on a board that says it burns gas.** Six dumps carry the field and
# exactly one has ever read non-zero — the gas unit, at 31, every burner lit. The
# five electric NE boards all read 0, and a permanent 0 cannot be told apart from a
# field the board does not implement. Publishing "no burner is on" from it would be
# a reading invented out of a sentinel, which is the mistake this registry has
# already shipped once. `Fuel_Gas` in `/mode/vs/0`'s options[] is the discriminator
# the reference settled on: both gas boards in its evidence carry it and none of the
# electric ones carries any `Fuel_` token.
#
# An electric owner whose mask reads non-zero is what would lift the gate.
HREF_COOKTOP_MONITORING = "/cooktopmonitoring/vs/0"
FIELD_BURNER_MASK = "x.com.samsung.da.cooktopMonitoring"

# Bit order as verified on the gas unit, least significant bit first.
_MASK_BURNER_TITLES = (
    {"en": "Front left", "ko": "왼쪽 앞"},
    {"en": "Back left", "ko": "왼쪽 뒤"},
    {"en": "Center", "ko": "가운데"},
    {"en": "Back right", "ko": "오른쪽 뒤"},
    {"en": "Front right", "ko": "오른쪽 앞"},
)


def _burner_mask(rep):
    try:
        return int(rep.get(FIELD_BURNER_MASK))
    except (TypeError, ValueError):
        return None


def _mask_decodable(rep, resources) -> bool:
    """Whether this board's mask may be read as burner positions.

    Three conditions, and the middle one is the whole point of the gate:

    - the field parses as an integer at all;
    - the board declares `Fuel_Gas`, because that is the only kind of board the bit
      order was ever verified on;
    - no `/cooktop/status/vs/0` burnerList is present. A board publishing both would
      have every burner listed twice, and burnerList wins — it carries state, power
      level and a timer per burner, where the mask carries one bit. No dump in the
      corpus carries both, so this arm is precautionary.

    The stub carve-out applies to `/mode/vs/0` rather than to the mask's own
    resource: at discovery the mode resource may not be fetched yet, and treating
    that as "not a gas board" would unbind the burners permanently.
    """
    if _burner_mask(rep) is None:
        return False
    if (resources.get("/cooktop/status/vs/0") or {}).get("x.com.samsung.da.burnerList"):
        return False
    mode = resources.get("/mode/vs/0")
    if mode is None or is_stub_rep(mode):
        return True
    options = mode.get("x.com.samsung.da.options")
    if not isinstance(options, list):
        return False
    return any(isinstance(o, str) and o == "Fuel_Gas" for o in options)


def _mask_burner_state(bit: int):
    def read(rep, _resources):
        mask = _burner_mask(rep)
        return None if mask is None else ("On" if mask >> bit & 1 else "Off")

    return read


def _mask_any_active(rep, _resources):
    mask = _burner_mask(rep)
    return None if mask is None else mask != 0


def _mask_burner_specs():
    for bit, titles in enumerate(_MASK_BURNER_TITLES):
        yield Spec(
            f"localthings_burner_state.{bit + 1}", HREF_COOKTOP_MONITORING,
            _mask_burner_state(bit), exists=_mask_decodable,
            titles={k: f"{v} — state" if k == "en" else f"{v} 상태"
                    for k, v in titles.items()},
        )
    yield Spec("localthings_burner_any_active", HREF_COOKTOP_MONITORING,
               _mask_any_active, exists=_mask_decodable)


# The same DAWIT 3.0 generation turns up on a range: the OS70H30E
# (TP1X_DA-KS-RANGE-0103X, reference #726) reports its oven half only as
# `/oven/status/vs/0` and `/oven/settings/status/vs/0`, with no `/oven/vs/0`,
# `/mode/vs/0`, `/temperatures/vs/0` or `/doors/vs/0` behind it. Before this it
# bound the cooktop and nothing of the oven at all.
RANGE = Registry(
    name="range", device_class="other",
    titles={"en": "Samsung Range", "ko": "삼성 레인지"},
    specs=(*shared.POWER, *shared.UNIVERSAL, *shared.OPERATIONAL,
             *shared.CYCLE_STOP_ONLY, *_oven_specs(), *_microwave_gen2_specs(),
             *_mask_burner_specs()),
)

# --- gas cooktop ----------------------------------------------------------
#
# A different family from the induction cooktop: burner state is embedded in
# /mode/vs/0's options array. Read-only in the reference and here.

GAS_COOKTOP = Registry(
    name="cooktop",
    device_class="other",
    titles={"en": "Samsung Gas Cooktop", "ko": "삼성 가스쿡탑"},
    specs=(
        *shared.ALARMS,
        *shared.FIRMWARE,
        Spec("localthings_power_state", "/power/vs/0",
             shared.flag("x.com.samsung.da.power")),
        Spec("localthings_burner_any_active", "/mode/vs/0", lambda rep, _r:
             _any_burner_active(rep)),
    ),
)

_BURNER_IDLE = {"off", "ready"}


def _any_burner_active(rep):
    """True when any `OperationState<n>_<value>` option is not idle."""
    options = rep.get("x.com.samsung.da.options")
    if not isinstance(options, list):
        return None
    seen = False
    for option in options:
        if not isinstance(option, str) or not option.startswith("OperationState"):
            continue
        _, _, value = option.partition("_")
        if not value:
            continue
        seen = True
        if value.strip().lower() not in _BURNER_IDLE:
            return True
    return False if seen else None


# --- range hood -----------------------------------------------------------
#
# Verified against an AHD-WW-TP1-22-COMMON. Every field name and every supported
# value below was read off that unit, because the first version of this registry
# guessed them (`fanSpeed`, `status`, `/hood/filter/vs/0`) and guessed wrong: not
# one of them matched, so the hood paired and then sat there with no working
# control at all. Nothing here is inferred from the field's name.

HREF_HOOD_FAN = "/hood/fanspeed/vs/0"
HREF_HOOD_LAMP = "/hood/lamp/vs/0"
HREF_AIRLEVEL = "/airlevelcheck/vs/0"
HREF_HOOD_FILTER = "/filter/hoodfilter/vs/0"

FIELD_FAN_SPEED = "x.com.samsung.da.hood.fanSpeed"
FIELD_FAN_SUPPORTED = "x.com.samsung.da.hood.supportedFanSpeed"
# Reference #201: the form used by boards that omit supportedFanSpeed entirely.
FIELD_FAN_MIN = "x.com.samsung.da.hood.settableMinFanSpeed"
FIELD_FAN_MAX = "x.com.samsung.da.hood.settableMaxFanSpeed"
FIELD_AUTO_OPERATION = "x.com.samsung.da.hood.autoOperation"
FIELD_LAMP_POWER = "x.com.samsung.lamp.power"
FIELD_LAMP_CURRENT = "x.com.samsung.lamp.current"
FIELD_LAMP_RANGE = "x.com.samsung.lamp.range"


def _codes(rep, field) -> list:
    """The device's supported values for `field`, in the order it reports them."""
    return [str(code) for code in (rep.get(field) or ()) if str(code) != ""]


def _field_codes(field):
    """Codes read straight from a supported-values list."""
    return lambda rep: _codes(rep, field)


def _fan_codes(rep) -> list:
    """The hood's fan-speed codes, from whichever form the board reports.

    The verified AHD-WW-TP1-22 lists them in `supportedFanSpeed`, but reference
    #201 found boards that omit that field and advertise a
    `settableMinFanSpeed`/`settableMaxFanSpeed` pair instead. Without this those
    hoods bound the capability and then had no codes at all: nothing to read, a
    write that could never resolve, and an empty slider.

    The range is only used as a fallback. Where both forms are present the
    explicit list wins, because it is the one that can describe a
    non-contiguous set — which the verified hood's 14-18 happens not to be, but
    which nothing guarantees.
    """
    supported = _codes(rep, FIELD_FAN_SUPPORTED)
    if supported:
        return supported
    low, high = as_int(rep.get(FIELD_FAN_MIN)), as_int(rep.get(FIELD_FAN_MAX))
    if low is None or high is None or low > high:
        return []
    return [str(code) for code in range(low, high + 1)]


def _read_level(value_field, codes_of):
    """Report a device code as its 1-based position in the supported list.

    The verified hood calls its five fan speeds "14" through "18" and its two lamp
    levels "1" and "2". Surfacing the raw codes would put a slider from 14 to 18 in
    front of the user, and would break outright on a unit whose codes are not
    contiguous. The position is stable, reads as a level, and needs no assumption
    about what the codes mean — only that the device lists them in order.
    """

    def read(rep, _resources):
        codes = codes_of(rep)
        current = rep.get(value_field)
        if current is None or not codes:
            return None
        try:
            return codes.index(str(current)) + 1
        except ValueError:
            # A current value outside the advertised list: report nothing rather
            # than a position that would be wrong.
            return None

    return read


def _write_level(path, value_field, codes_of):
    def write(value, rep):
        codes = codes_of(rep)
        index = as_int(value)
        if not codes or index is None or not 1 <= index <= len(codes):
            return None
        return path, {value_field: codes[index - 1]}

    return write


def _level_options(codes_of):
    def options(rep, _resources) -> dict:
        codes = codes_of(rep)
        return {"min": 1, "max": len(codes), "step": 1} if codes else {}

    return options


def _has_codes(codes_of):
    """Bind a level capability only where the device advertises the levels.

    Without this a board that reports neither form gets a slider it cannot
    honour. The reference reaches the same place from the other direction — it
    drops the SET_SPEED feature when `speed_count` is 0 — but a Homey capability
    is all-or-nothing, so the gate has to be on the capability itself.
    """
    return lambda rep, _resources: bool(codes_of(rep))


def _has(field):
    return lambda rep, _resources: field in rep


def _read_filter_status_alarm(rep, _resources):
    """The hood reports filter state as a word, not as an alarm row."""
    status = rep.get("x.com.samsung.da.filterStatus")
    if status is None:
        return None
    return str(status).strip().lower() not in ("normal", "", "none")


RANGE_HOOD = Registry(
    name="range_hood",
    device_class="fan",
    titles={"en": "Samsung Range Hood", "ko": "삼성 주방 후드"},
    specs=(
        # The hood answers on both power forms; POWER was missing entirely before,
        # which is why the appliance could not be switched on or off.
        *shared.POWER,
        *shared.ALARMS,
        *shared.ENERGY,
        *shared.FIRMWARE,
        Spec("localthings_hood_fan_speed", HREF_HOOD_FAN,
             _read_level(FIELD_FAN_SPEED, _fan_codes),
             _write_level(["hood", "fanspeed", "vs", "0"],
                          FIELD_FAN_SPEED, _fan_codes),
             exists=_has_codes(_fan_codes),
             options=_level_options(_fan_codes)),
        Spec("localthings_auto_ventilation", HREF_HOOD_FAN,
             shared.flag(FIELD_AUTO_OPERATION),
             exists=_has(FIELD_AUTO_OPERATION)),
        # Periodic air-quality sensing. Bound here first because the reference
        # exposed the resource on the hood alone, calling it scheduler plumbing on
        # the air conditioner and the purifier; that is no longer the reason to
        # stop at the hood, since the reference has since taken it up on the
        # purifier (its #268) and the purifier's copy above follows.
        #
        # All read-only, and the level and action are free-form strings rather than
        # enums for a measured reason: our unit reports autoExeState 'Sensing' while
        # its own supportedAutoExeState lists only ['Airpurify', 'Alarm'], so a picker
        # built from the supported list could not even display the current value. The
        # 'Kr1' grade's scale is still unknown — docs/BACKLOG.md.
        Spec("localthings_air_sensing", HREF_AIRLEVEL,
             shared.flag("x.com.samsung.da.periodicSensingActivationState")),
        Spec("localthings_air_sensing_state", HREF_AIRLEVEL,
             shared.text("x.com.samsung.da.sensingState")),
        Spec("localthings_air_sensing_level", HREF_AIRLEVEL,
             shared.text("x.com.samsung.da.lastSensingLevel")),
        Spec("localthings_air_sensing_action", HREF_AIRLEVEL,
             shared.text("x.com.samsung.da.autoExeState")),
        # Titled per device: the shared capability is the air conditioner's panel
        # indicator, which "표시등" describes correctly, but on a hood the same
        # capability drives the light over the cooktop.
        Spec("localthings_display_light", HREF_HOOD_LAMP,
             shared.flag(FIELD_LAMP_POWER),
             shared.write_flag(["hood", "lamp", "vs", "0"], FIELD_LAMP_POWER),
             titles={"en": "Light", "ko": "조명"}),
        Spec("localthings_lamp_brightness", HREF_HOOD_LAMP,
             _read_level(FIELD_LAMP_CURRENT, _field_codes(FIELD_LAMP_RANGE)),
             _write_level(["hood", "lamp", "vs", "0"],
                          FIELD_LAMP_CURRENT, _field_codes(FIELD_LAMP_RANGE)),
             exists=_has(FIELD_LAMP_RANGE),
             options=_level_options(_field_codes(FIELD_LAMP_RANGE))),
        Spec("localthings_filter_usage", HREF_HOOD_FILTER, shared._filter_percent),
        Spec("localthings_alarm_filter", HREF_HOOD_FILTER,
             _read_filter_status_alarm),
        Spec("localthings_air_quality", "/sensors/vs/0",
             lambda rep, _r: _sensor(rep, "CleanLevel"),
             exists=shared.has_sensor_type("CleanLevel")),
        Spec("localthings_dust_pm10", "/sensors/vs/0",
             lambda rep, _r: _sensor(rep, "Dust"),
             exists=shared.has_sensor_type("Dust")),
        Spec("measure_pm25", "/sensors/vs/0",
             lambda rep, _r: _sensor(rep, "FineDust"),
             exists=shared.has_sensor_type("FineDust")),
        Spec("localthings_dust_pm1", "/sensors/vs/0",
             lambda rep, _r: _sensor(rep, "SuperFineDust"),
             exists=shared.has_sensor_type("SuperFineDust")),
    ),
)

# --- EHS heat pump ---------------------------------------------------------

# Samsung's Eco Heating System, an air-to-water heat pump (TP1X_DA_AC_EHS).
# Shares the DA_AC_ board prefix with the room air conditioners but not their
# resource shape: two independent loops, zone1 for space heating and dhw for
# domestic hot water, each with its own mode and temperature hrefs.
#
# Only the parts that map onto capabilities this app already defines are bound.
# The zone mode, the whole hot-water loop and the away switch need capabilities
# and icons of their own, and there is no EHS here to check any of it against —
# see docs/BACKLOG.md rather than guessing at a heat pump's controls.
#
# The setpoint is leaving-water temperature, not room temperature, which is why
# the reference notes its `type=Water` field is not a literal water reading.

HREF_EHS_TEMPERATURES = "/temperatures/indoor/vs/0"

EHS = Registry(
    name="ehs",
    device_class="heater",
    titles={"en": "Samsung Heat Pump", "ko": "삼성 열펌프"},
    specs=(
        *shared.POWER,
        *shared.UNIVERSAL,
        Spec("measure_temperature", HREF_EHS_TEMPERATURES,
             lambda rep, _r: as_float(rep.get("x.com.samsung.da.current"))),
        Spec("target_temperature", HREF_EHS_TEMPERATURES,
             lambda rep, _r: as_float(rep.get("x.com.samsung.da.desired")),
             lambda value, _rep: (["temperatures", "indoor", "vs", "0"],
                                  {"x.com.samsung.da.desired": str(float(value))}),
             options=lambda rep, _r: _ehs_setpoint_options(rep)),
        # The cycle log, decoded. See lib/registry/ehs_cycle.py for the byte map
        # and for which of its offsets are bound — only the ones a second
        # resource in the same dump agrees with.
        Spec("measure_temperature.flow", ehs_cycle.HREF,
             ehs_cycle.read_flow_temperature,
             titles={"en": "Flow", "ko": "공급 수온"}),
        Spec("measure_temperature.return", ehs_cycle.HREF,
             ehs_cycle.read_return_temperature,
             titles={"en": "Return", "ko": "환수 수온"}),
        Spec("measure_temperature.outdoor", ehs_cycle.HREF,
             ehs_cycle.read_outdoor_temperature,
             exists=ehs_cycle.outdoor_temperature_unmeasured,
             titles={"en": "Outdoor", "ko": "실외"}),
        Spec("localthings_flow_rate", ehs_cycle.HREF, ehs_cycle.read_flow_rate),
        Spec("localthings_pump_speed", ehs_cycle.HREF, ehs_cycle.read_pump_speed),
        Spec("localthings_compressor_hz", ehs_cycle.HREF,
             ehs_cycle.read_compressor_hz),
    ),
)


def _ehs_setpoint_options(rep) -> dict:
    """Bounds from the resource, falling back to the range the reference uses.

    Its defaults are 5-30 in half degrees; a board that reports its own minimum,
    maximum or increment overrides them.
    """
    low = as_float(rep.get("x.com.samsung.da.minimum"))
    high = as_float(rep.get("x.com.samsung.da.maximum"))
    step = as_float(rep.get("x.com.samsung.da.increment"))
    return {
        "min": 5.0 if low is None else low,
        "max": 30.0 if high is None else high,
        "step": 0.5 if step is None else step,
        "decimals": 1,
    }


# --- air quality monitor ---------------------------------------------------

# Reference #210 (ASM-KR-TP1-22 board): a battery-powered air-quality puck with
# no controllable state at all, so this is sensors only. No POWER — the board has
# no /power/* resource, only /energy/battery/vs/0.
#
# Built entirely from readings this app already maps for the air purifier, so it
# adds no capability definitions of its own. Two of the reference's resources are
# left out rather than guessed at: /dnd/vs/0 is a start/end time pair with no
# matching Homey capability type, and /airqualitystandard/vs/0 is a free-text
# standard name. Neither is verifiable here — see docs/BACKLOG.md.

AIR_MONITOR = Registry(
    name="air_monitor",
    device_class="sensor",
    titles={"en": "Samsung Air Monitor", "ko": "삼성 에어모니터"},
    specs=(
        *shared.UNIVERSAL,
        Spec("localthings_air_quality", "/sensors/vs/0",
             lambda rep, _r: _sensor(rep, "CleanLevel"),
             exists=shared.has_sensor_type("CleanLevel")),
        Spec("measure_pm25", "/sensors/vs/0", lambda rep, _r: _sensor(rep, "FineDust"),
             exists=shared.has_sensor_type("FineDust")),
        Spec("localthings_dust_pm10", "/sensors/vs/0",
             lambda rep, _r: _sensor(rep, "Dust"),
             exists=shared.has_sensor_type("Dust")),
        Spec("localthings_dust_pm1", "/sensors/vs/0",
             lambda rep, _r: _sensor(rep, "SuperFineDust"),
             exists=shared.has_sensor_type("SuperFineDust")),
        Spec("measure_co2", "/sensors/vs/0", lambda rep, _r: _sensor(rep, "CO2"),
             exists=shared.has_sensor_type("CO2")),
        Spec("measure_humidity", "/humidity/vs/0",
             lambda rep, _r: as_float(rep.get("x.com.samsung.da.humidity"))),
        Spec("measure_battery", "/energy/battery/vs/0",
             lambda rep, _r: as_float(rep.get("x.com.samsung.da.battery"))),
    ),
)


# --- water purifier -------------------------------------------------------

WATER_PURIFIER = Registry(
    name="water_purifier",
    device_class="other",
    titles={"en": "Samsung Water Purifier", "ko": "삼성 정수기"},
    specs=(
        *shared.UNIVERSAL,
        *shared.WATER_FILTER,
        *shared.WATER_METER,
        # Reference #196 (AILITE_DA-REF-WATERPURIFIER, RWP70F15ANW) found these
        # two hrefs on this family, at the same paths the air conditioner and
        # air purifier already read. Its own note is worth keeping: this board's
        # supportedModes are voice/fixedTone/mute, which match neither of the
        # other two families' value sets. That is only a hazard for a writer
        # choosing from a hardcoded list — our sound mode is a free-form
        # read-only string, so an unfamiliar value reports rather than rejects.
        *shared.SOUND,
        # Neither `/lock/vs/0` nor `/status/vs/0` exists on this family. The
        # reference's TP2X_WATERPURIFIER_20K dump settles what BACKLOG had left open
        # for want of hardware: the locks live on `/status/lock/vs/0`, there are
        # three of them, and they read Locked/Unlocked rather than On/Off — so the
        # old single toggle was reading a missing field on a missing resource and
        # would have written to one too.
        Spec("localthings_child_lock.hotwater", "/status/lock/vs/0",
             shared.flag("x.com.samsung.da.hotwaterLock", on="Locked"),
             shared.write_flag(["status", "lock", "vs", "0"],
                               "x.com.samsung.da.hotwaterLock",
                               on="Locked", off="Unlocked"),
             titles={"en": "Hot water lock", "ko": "온수 잠금"}),
        Spec("localthings_child_lock.coldwater", "/status/lock/vs/0",
             shared.flag("x.com.samsung.da.coldwaterLock", on="Locked"),
             shared.write_flag(["status", "lock", "vs", "0"],
                               "x.com.samsung.da.coldwaterLock",
                               on="Locked", off="Unlocked"),
             titles={"en": "Cold water lock", "ko": "냉수 잠금"}),
        Spec("localthings_child_lock.buzzer", "/status/lock/vs/0",
             shared.flag("x.com.samsung.da.buzzLock", on="Locked"),
             shared.write_flag(["status", "lock", "vs", "0"],
                               "x.com.samsung.da.buzzLock",
                               on="Locked", off="Unlocked"),
             titles={"en": "Button lock", "ko": "버튼 잠금"}),
        Spec("localthings_operation_state", "/status/waterpurifier/vs/0",
             shared.text("x.com.samsung.da.status")),
        # Same resource, and the one field on it whose meaning is unambiguous.
        Spec("alarm_contact", "/status/waterpurifier/vs/0",
             lambda rep, _r: shared.read_open_state(
                 {"openState": rep.get("x.com.samsung.da.filterDoorStatus")})),
    ),
)

# --- vacuum station -------------------------------------------------------

VACUUM_STATION = Registry(
    name="vacuum_station",
    device_class="other",
    titles={"en": "Samsung Clean Station", "ko": "삼성 청정스테이션"},
    specs=(
        *shared.POWER,
        *shared.UNIVERSAL,
        # Every path and field here was wrong, and none of them exists on the
        # appliance: the station's state is `/status/cleanstation/vs/0`, not
        # `/cleanstation/status/vs/0`, and the dust bag is two resources under
        # `/component/station/`, not one `/dustbag/vs/0`. Field names too — all three
        # are vendor-prefixed. Read off the reference's own A-VSKR-TP1-22 (VS9500AL)
        # dump; this registry could not have reported anything before.
        Spec("localthings_operation_state", "/status/cleanstation/vs/0",
             shared.text("x.com.samsung.da.status")),
        Spec("localthings_alarm_dustbag", "/component/station/dustbag/vs/0",
             shared.flag("x.com.samsung.da.status", on="full")),
        # A raw counter, not a percentage: unlike every filterUsage on these boards
        # this resource ships no capacity or resolution beside it, so there is nothing
        # to normalise against. The old mapping declared it a 0-100% reading, which
        # the dump's 506 would have pinned at the top of forever. The reference reads
        # it the same way and says so.
        Spec("localthings_dustbag_usage", "/component/station/dustbagusage/vs/0",
             lambda rep, _r: as_float(rep.get("x.com.samsung.da.dustbagUsage"))),
        # The station's two automatic behaviours, writable as the reference has them:
        # emptying the vacuum into the bin, and closing the lid afterwards. Its own
        # dump carries both as On/Off with the usual convention. The third field on
        # this resource, desiredDischargingTime, is a picker whose choices come from
        # supportedDischargingTime — left out for the reason the tank light's colour
        # was, and recorded in docs/BACKLOG.md.
        Spec("localthings_auto_empty", "/setting/dustbin/vs/0",
             shared.flag("x.com.samsung.da.autoEmpty"),
             shared.write_flag(["setting", "dustbin", "vs", "0"],
                               "x.com.samsung.da.autoEmpty")),
        Spec("localthings_auto_close", "/setting/dustbin/vs/0",
             shared.flag("x.com.samsung.da.autoClose"),
             shared.write_flag(["setting", "dustbin", "vs", "0"],
                               "x.com.samsung.da.autoClose")),
    ),
)


# --- air dresser ----------------------------------------------------------

AIR_DRESSER = Registry(
    name="air_dresser",
    device_class="other",
    titles={"en": "Samsung AirDresser", "ko": "삼성 에어드레서"},
    specs=(
        *shared.POWER,
        *shared.UNIVERSAL,
        *shared.OPERATIONAL,
        *shared.CYCLE_CONTROL,
        *DRUM_CLEAN,
        # `/airdresser/vs/0` does not exist. Three reference dumps of this family
        # (TP1_21, TP2_20 and the original) put sanitize on its own option resource
        # and the appliance's settings on `/washer/vs/0` — an AirDresser answers as a
        # washer, which is also why the reference needs no AirDresser-specific wiring
        # for the rest of it.
        Spec("localthings_sanitize", "/airdresseroption/sanitize/vs/0",
             shared.flag("x.com.samsung.da.sanitize"),
             shared.write_flag(["airdresseroption", "sanitize", "vs", "0"],
                               "x.com.samsung.da.sanitize")),
        Spec("localthings_wrinkle_prevent", HREF_WASHER,
             shared.flag("x.com.samsung.da.wrinklePrevent"),
             shared.write_flag(["washer", "vs", "0"],
                               "x.com.samsung.da.wrinklePrevent")),
    ),
)


# --- board tokens ---------------------------------------------------------
# Straight from the reference's _BOARD_TOKEN_TO_KEY and _CONSUMER_PREFIX_TO_KEY.

# --- microfiber filter ----------------------------------------------------
#
# A lint filter that sits on a washer's drain (AMF board; reference #475, #626).
# It is plumbed like a washer and reports a washer's resources — an empty
# `/washer/vs/0`, a course resource listing only the app's home-care wizard, a
# laundry job status — but there is no washer behind them, so none of that is
# bound here. The reference shared its washer registry until #626 and split it
# out for exactly that reason: the filter was being given a cycle select, a
# delay, a start button and a child lock with no hardware behind any of them.
#
# What it really has is the machine state it shares with the laundry family, its
# own activity vocabulary on the same resource, and the two filter resources.
# `progress` here is **not** the laundry progress: its values are the filter's own
# (Filtering, Bypassing, Waiting, Stopping, Sensing), so it is read as text rather
# than through `shared.OPERATIONAL`, whose progress reading expects a percentage.

HREF_FILTER_STATUS = "/filterstatus/vs/0"


def _filter_blockage(rep, _resources):
    """The filter reporting itself blocked. Compared case-insensitively because a
    firmware casing variant must not quietly read as "no problem" — the board
    advertises `["Blockage", "Normal"]` but nothing guarantees the casing."""
    notice = rep.get("filterStatusNotice")
    if not isinstance(notice, str) or not notice.strip():
        return None
    return notice.strip().lower() == "blockage"


MICROFIBER_FILTER = Registry(
    name="microfiber_filter",
    device_class="other",
    titles={"en": "Samsung Microfiber Filter", "ko": "삼성 미세플라스틱 필터"},
    specs=(
        *shared.POWER,
        *shared.UNIVERSAL,
        *shared.WATER_FILTER,
        Spec("localthings_machine_state", shared.HREF_OPERATIONAL,
             shared.text("x.com.samsung.da.state")),
        Spec("localthings_filter_activity", shared.HREF_OPERATIONAL,
             shared.text("x.com.samsung.da.progress")),
        Spec("localthings_alarm_filter", HREF_FILTER_STATUS, _filter_blockage,
             titles={"en": "Blocked", "ko": "막힘"}),
    ),
)


BOARD_TOKENS = {
    "REF": REFRIGERATOR,
    "ADW": DISHWASHER,
    "AHD": RANGE_HOOD,
    "AIR": AIR_PURIFIER,
    "TVTL": AIR_PURIFIER,
    # TP6X_VTL_16K, reference issue #608. That unit speaks the 8888 bridge
    # protocol this app does not implement, so nothing here can reach it today
    # and the entry buys only one thing: a VTL board that ever does answer over
    # CoAP lands on the purifier registry instead of falling through to the
    # unknown-type path. Costs a line; the alternative was a declared divergence
    # saying the same thing at ten times the length.
    "VTL": AIR_PURIFIER,
    "VTWW": AIR_PURIFIER,
    # A next-gen BESPOKE Cube Air board, AVT-WW-TP1-23-AXX500. Same lineage and
    # the same resource surface as VTWW, but the "-WW-" delimiter falls one letter
    # to the left ("A-VTWW-" became "AVT-WW-"), which splits into a token the VTWW
    # entry cannot see. Reference issue #190.
    "AVT": AIR_PURIFIER,
    "DHM": DEHUMIDIFIER,
    "OVEN": OVEN,
    "MICROWAVE": MICROWAVE,
    "RANGE": RANGE,
    "CT": GAS_COOKTOP,
    "WATERPURIFIER": WATER_PURIFIER,
    "VSKR": VACUUM_STATION,
    # Reference #219 — the same stick-vacuum clean station as VSKR on a different
    # regional board. Two tokens, one family.
    "VSWW": VACUUM_STATION,
    "DF": AIR_DRESSER,
    "ASM": AIR_MONITOR,             # reference #210 — Air Monitor Plus
    "EHS": EHS,                     # air-to-water heat pump
    # Reference #475/#626 — the microfiber lint filter on a washer's drain.
    "AMF": MICROFIBER_FILTER,
}

# Consumer-model prefixes, matched against the *start* of a '_'-delimited segment of
# `description`. Deliberately separate from the board tokens and consulted only
# after them: 'WAC' (window air conditioner) also starts with 'WA' (top-load
# washer), so a two-letter prefix must never outrank a specific board token.
CONSUMER_PREFIXES = {
    "WW": WASHER,
    "WD": WASHER,
    "WF": WASHER,
    "WV": WASHER,
    "WA": WASHER,
    "DV": DRYER,
    "DW": DISHWASHER,
}
