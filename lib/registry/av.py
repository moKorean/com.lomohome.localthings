"""What the soundbar and TV mappings share."""

import functools

from .base import Spec, ValueNotAdvertised


def path(href: str) -> list[str]:
    return href.strip("/").split("/")


def writable(rep: dict) -> bool:
    """Whether the resource says it takes writes. A 2018 TV leaves `if` out of its
    answers; that says nothing either way, so the TV gets to refuse for itself."""
    interfaces = rep.get("if")
    return not interfaces or bool({"oic.if.a", "oic.if.rw"} & set(interfaces))


def a_bool(value) -> bool | None:
    return value if isinstance(value, bool) else None


def a_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _is(check, field, rep, resources) -> bool:
    return writable(rep) and check(rep.get(field)) is not None


def toggle(capability: str, href: str, field: str, **extra) -> Spec:
    """A setting the device holds as true or false."""
    return Spec(
        capability=capability, href=href,
        read=lambda rep, _r: a_bool(rep.get(field)),
        write=lambda value, _rep: (path(href), {field: bool(value)}),
        exists=functools.partial(_is, a_bool, field), **extra)


def volume(href: str) -> tuple[Spec, Spec]:
    """Volume and mute. Homey's volume runs from 0 to 1 and the device's from 0 to 100."""

    def level(rep, _resources=None):
        value = a_number(rep.get("volume"))
        return None if value is None else round(min(max(value, 0), 100) / 100, 2)

    return (
        Spec(capability="volume_set", href=href, read=level,
             write=lambda value, _rep: (
                 path(href), {"volume": round(min(max(float(value), 0), 1) * 100)}),
             exists=functools.partial(_is, a_number, "volume"),
             options=lambda _rep, _r: {"step": 0.01, "decimals": 2}),
        toggle("volume_mute", href, "mute"),
    )


def choice(capability: str, href: str, field: str, offered, labels=None, **extra) -> Spec:
    """One of the values the device itself lists.

    `offered(rep)` is `{value: name}`. The picker is narrowed to it per device, by the
    capability option `values` that Homey has had since 12.0.1. The list in the manifest
    is every value seen in a dump, for the time before that is applied.

    What the device holds can be missing from its own list: a TV leaves out an input
    that is not connected, and a picture mode it chose by itself. It is shown all the
    same, or the old one would stay on the tile, and choosing it is refused.
    """
    labels = labels or {}

    def read(rep, _resources):
        value = rep.get(field)
        return value if isinstance(value, str) and (value or "" in labels) else None

    def options(rep, _resources):
        shown = dict(offered(rep))
        current = read(rep, _resources)
        if current is not None:
            shown.setdefault(current, current)
        return {"values": [
            {"id": value or NOTHING,
             "title": labels.get(value) or {"en": name, "ko": name}}
            for value, name in shown.items()]}

    def write(value, rep):
        if value not in offered(rep):
            raise ValueNotAdvertised(value, list(offered(rep)))
        return path(href), {field: value}

    return Spec(
        capability=capability, href=href,
        read=lambda rep, r: NOTHING if read(rep, r) == "" else read(rep, r),
        write=write, options=options, confirm=True,
        exists=lambda rep, _r: writable(rep) and bool(offered(rep)), **extra)


# Shown for an empty value, which a picker cannot hold.
NOTHING = "none"
