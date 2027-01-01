"""Registry primitives: how one OCF resource maps to one Homey capability.

The reference integration emits Home Assistant entities, which can carry dynamic
options and arbitrary units. Homey instead has a fixed capability per device with
enum values declared statically in the manifest, so the mapping here is
capability-centric: each Spec owns a Homey capability id, the resource it reads
from, and optionally how to write it back.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


class ValueNotAdvertised(Exception):
    """A write was refused because the unit's own supported-value list lacks it.

    Distinct from the app's static list refusing a value it never declared. Both
    end as "this appliance does not support X", and telling them apart afterwards
    was impossible: a refused write sends nothing, so it leaves no log line and
    the message names only the value.

    That cost a diagnosis. On 2026-08-20 an air conditioner refused
    `wind_direction=All` nine times over 163 seconds, and by the time anyone
    looked the list read `["Left_And_Right","All"]` again — All included. The list
    can only have come from the appliance (a pushed update merges, an optimistic
    post-write update touches only the keys sent, and an absent list passes the
    gate), but which list the gate actually saw was gone.

    So the write path carries it up and the message names it. The next occurrence
    answers the question by itself instead of needing a reproduction that, tried
    on 2026-08-21, did not reproduce.
    """

    def __init__(self, value, supported, lasting=False):
        super().__init__(f"{value!r} not in {supported!r}")
        self.value = value
        self.supported = supported
        # The unit does not have it at all, so asking again is no use. Not for a list
        # like the one above, which was whole again when somebody looked.
        self.lasting = lasting


class NeverOffered(RuntimeError):
    """What the user is told about a `lasting` one: no reason to retry the write."""


@dataclass(frozen=True)
class Spec:
    """One Homey capability backed by one OCF resource.

    read:  (rep, resources) -> value, or None to leave the capability alone.
           Returning None matters — a resource that is a stub or missing a field
           must not clobber a good value with a wrong one.
    write: (value, rep) -> (path_segs, body) for the POST, or None for
           read-only capabilities.
    """

    capability: str
    href: str
    read: Callable[[dict, dict], Any]
    write: Callable[[Any, dict], tuple[list[str], dict]] | None = None
    # Presence gate for capabilities that only apply to some units of a type —
    # a three-burner cooktop must not be given a fourth burner's controls. The
    # reference calls the same thing exists_fn. Declaring a generous superset and
    # gating it here is what lets one registry cover hardware variants.
    exists: Callable[[dict, dict], bool] | None = None
    # Per-language title for a sub-capability (e.g. burner 2), which Homey needs
    # supplied per device via capabilitiesOptions rather than in the manifest.
    titles: dict | None = None
    # (rep, resources) -> extra capabilityOptions for this capability. Ranges have
    # to come from the device: a slider offering values the appliance rejects looks
    # like the app is broken. Homey only accepts these per device, not in the
    # manifest, because they differ per unit.
    options: Callable[[dict, dict], dict] | None = None
    # resources -> the values this unit accepts, for a write whose list lives on
    # another resource than the value does. An empty list means the unit does not say,
    # and the write is refused: this is for settings where a guess costs the user
    # something, like a washing machine started on the wrong cycle.
    accepts: Callable[[dict], list] | None = None
    # Read the value back after writing and fail if the appliance let it go. For
    # writes that have been acknowledged and dropped on real units.
    confirm: bool = False
    # Other resources the appliance changes by itself when this one is written. Read
    # again shortly after, because the push that says so can be lost.
    also_moves: tuple[str, ...] = ()
    # Give up on a silent session early and send again on a new one. Only for a write
    # that does no harm when it arrives twice.
    urgent: bool = False
    # A command that acts on the current state, such as "next track": nothing to read
    # back, and never sent twice.
    relative: bool = False
    # resources -> whether a write has anything to act on right now. For one that is
    # acknowledged and then does nothing.
    ready: Callable[[dict], bool] | None = None

    @property
    def writable(self) -> bool:
        return self.write is not None

    def applies(self, resources: dict) -> bool:
        rep = resources.get(self.href)
        if not rep:
            return False
        if self.exists is None:
            return True
        try:
            return bool(self.exists(rep, resources))
        except Exception:
            return False


@dataclass(frozen=True)
class Registry:
    """Everything needed to drive one appliance type."""

    name: str
    device_class: str  # Homey device class, e.g. 'thermostat'
    specs: tuple[Spec, ...]
    # Display names per language, used for the device's initial name. A Homey
    # device name is a plain user-editable string rather than an i18n object, so
    # the language has to be chosen when the device is created; the user can
    # rename it afterwards either way.
    titles: dict = None
    # The Homey driver that takes this type. No other one may pair it.
    driver: str = "appliance"

    def title(self, language: str = "en") -> str:
        titles = self.titles or {}
        return titles.get((language or "en")[:2].lower()) or titles.get("en") or self.name

    def capabilities(self, resources: dict) -> list[str]:
        """Capability ids this device actually supports.

        Driven by which resources the appliance reported, so one generic driver
        can present only the controls a given unit really has.
        """
        seen = []
        for spec in self.specs:
            if spec.applies(resources) and spec.capability not in seen:
                seen.append(spec.capability)
        return seen

    def capability_options(self, resources: dict, language: str = "en") -> dict:
        """capabilitiesOptions for the capabilities this unit gets.

        Sub-capabilities (burner 1, burner 2, …) are indistinguishable in the UI
        without a per-instance title, and Homey only accepts those per device.
        """
        result = {}
        for spec in self.specs:
            if not spec.applies(resources):
                continue
            entry = {}
            if spec.titles:
                title = (spec.titles.get((language or "en")[:2].lower())
                         or spec.titles.get("en"))
                if title:
                    entry["title"] = title
            if spec.options:
                try:
                    extra = spec.options(resources.get(spec.href) or {}, resources)
                except Exception:
                    extra = None
                if isinstance(extra, dict):
                    entry.update(extra)
            if entry:
                result[spec.capability] = entry
        return result

    def spec_for(self, capability: str, resources: dict | None = None) -> Spec | None:
        """The spec backing `capability`, preferring one that applies to `resources`.

        Several capabilities are declared more than once on purpose — an OCF form and
        a vendor form of the same thing, or a per-instance resource and an aggregate
        fallback — with only one of them ever binding on a given appliance. Returning
        the first declaration regardless would send a write to a resource the
        appliance does not have, which it answers by doing nothing.

        `resources` is optional so callers that only want a spec's titles or
        writability keep working; those do not depend on which form bound.
        """
        candidates = [spec for spec in self.specs if spec.capability == capability]
        if resources is not None:
            for spec in candidates:
                if spec.applies(resources):
                    return spec
        return candidates[0] if candidates else None


# --- shared field readers -------------------------------------------------


def as_float(value) -> float | None:
    """Device fields are CBOR text strings far more often than numbers."""
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def as_int(value) -> int | None:
    parsed = as_float(value)
    return None if parsed is None else int(parsed)


def first_item(rep: dict) -> dict:
    """`x.com.samsung.da.items` is an array even where only one entry ever
    exists (temperature on every AC dump seen). Return entry id '0', else the
    first, else {}."""
    items = rep.get("x.com.samsung.da.items")
    if not isinstance(items, list) or not items:
        return {}
    for item in items:
        if isinstance(item, dict) and str(item.get("x.com.samsung.da.id")) == "0":
            return item
    return items[0] if isinstance(items[0], dict) else {}


# --- temperature units ----------------------------------------------------
#
# Homey's `measure_temperature` and `target_temperature` are Celsius by
# definition and it does the display conversion itself, so a board that reports
# Fahrenheit has to be converted here rather than labelled. Publishing its 37 as
# it stood is how a refrigerator at 37 °F showed 99 on a Homey set to Fahrenheit
# (issue #7): 37 was taken for Celsius and converted a second time.
#
# The unit is the appliance's own statement, `units: "F"` on the OCF resources and
# `unit: "Fahrenheit"` on the vendor ones. Nothing is inferred from the size of a
# number — 37 is a plausible reading in either unit.


def is_fahrenheit(unit) -> bool:
    return str(unit or "").strip().lower().startswith("f")


def to_celsius(value: float | None, unit) -> float | None:
    """`value` in the appliance's unit, as Celsius."""
    if value is None or not is_fahrenheit(unit):
        return value
    return round((value - 32) * 5 / 9, 1)


def from_celsius(value, unit) -> float:
    """A Celsius value from Homey, in the appliance's unit and unrounded."""
    number = float(value)
    return number * 9 / 5 + 32 if is_fahrenheit(unit) else number


# A whole degree Fahrenheit is 0.56 °C, so half-degree slider steps are the widest
# that still reach every one of them, from any starting point.
FAHRENHEIT_STEP = {"step": 0.5, "decimals": 1}
