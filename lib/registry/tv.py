"""TVs (`oic.d.tv`).

Ported from the reference's `registry/capabilities/tv.py` and `tvapps.py`, and its dumps
of six sets from 2018 to 2024. None of them was ever connected to this app.

What is a command here rather than a reading — turning on, tuning, starting an app — is
in lib/av/tv.py. Left out, because a TV acknowledged the write and did nothing (sound
output, ambient mode) or no write is confirmed (Art Mode).
"""

import re
from collections import Counter

from .av import choice, path, toggle, volume
from .base import Registry, Spec

PREFIX = "x.com.samsung.tv."
SWITCH = "/sec/tv/switch/binary"
AUDIO = "/sec/tv/audio"
INPUT = "/sec/tv/inputsource"
SOUND = "/sec/tv/mode/sound"
PICTURE = "/sec/tv/mode/picture"
CHANNEL = "/sec/tv/channel"
CONTENT = "/sec/tv/contentinfo"
LAUNCH = "/sec/tv/launchapp"
REMOTE = "/sec/tv/remotecontrol"
DEVICE_INFO = "/sec/tv/deviceinfo"

CURRENT = PREFIX + "currentMode"
NO_INPUT = {"": {"en": "Not reported", "ko": "알 수 없음"}}

CHANNEL_NUMBER = re.compile(r"\d+(?:[-.]\d+)?")


def modes(rep: dict) -> dict:
    """{id: name} of a mode resource. The names are the TV's own, in its language.

    Two inputs can both be called "PC". Those get their id added, and if that still
    leaves two alike, the ids stand for all of them.
    """
    rows = rep.get(PREFIX + "supportedModes")
    found = {}
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict):
            mode, name = row.get(PREFIX + "id"), row.get(PREFIX + "name")
            if isinstance(mode, str) and mode and isinstance(name, str) and name:
                found[mode] = name
    often = Counter(found.values())
    names = {mode: f"{name} ({mode})" if often[name] > 1 else name
             for mode, name in found.items()}
    return names if len(set(names.values())) == len(names) else {mode: mode for mode in found}


def _key(capability: str, name: str) -> Spec:
    """A key of the remote. The TV lists the resource that takes them and never answers
    for it, so that it is listed is all there is to go by."""
    return Spec(
        capability=capability, href=REMOTE, read=lambda _rep, _r: None, relative=True,
        also_moves=(CHANNEL, CONTENT, INPUT),
        write=lambda _value, _rep: (path(REMOTE), {
            PREFIX + "keyvalue": name, PREFIX + "keystatus": "pressAndRelease"}))


def _channel(rep: dict, resources: dict) -> str:
    """"4 - News 24 HD". The TV goes on naming the last channel while an input or an app
    is showing, so then there is none."""
    showing = (resources.get(CONTENT) or {}).get(PREFIX + "input")
    source = (resources.get(INPUT) or {}).get(CURRENT)
    if showing != "dtv" or source not in (None, "", "dtv"):
        return ""
    number, name = rep.get(PREFIX + "channelNumber"), rep.get(PREFIX + "channelName")
    return " - ".join(part for part in (number, name) if isinstance(part, str) and part)


def running_app(rep: dict) -> tuple[str, str] | None:
    """(id, name) of the app in front."""
    app, name = rep.get(PREFIX + "subtitle"), rep.get(PREFIX + "title")
    if rep.get(PREFIX + "input") != "webapp" or not isinstance(app, str) \
            or not isinstance(name, str):
        return None
    app, name = app.strip(), name.strip()
    # An id is one word. Anything else is the subtitle of what is playing.
    return (app, name) if app and name and len(app.split()) == 1 else None


def native_screens(rep: dict) -> list[str]:
    listed = rep.get(PREFIX + "supportedNativeApps")
    return [name.strip() for name in (listed if isinstance(listed, list) else ())
            if isinstance(name, str) and name.strip()]


def launch_body(rep: dict, known: dict, wanted: str) -> dict:
    """What starts `wanted`, a name or an id. `known` is {id: name} of the apps this TV
    has been seen running.

    Apps start by id and the TV's own screens by name. So does an app that was never
    seen, which the TV looks up by itself.
    """
    wanted = wanted.strip()
    same = wanted.casefold()
    app = wanted if wanted in known else next(
        (app for app, name in known.items() if name.casefold() == same), None)
    # A number such as 3201512006963, or a package such as kIciSQlYEM.plex.
    if app is None and len(wanted.split()) == 1 and (wanted.isdigit() or "." in wanted):
        app = wanted
    if app is not None:
        return {PREFIX + "targetAppId": app}
    return {PREFIX + "targetAppName": next(
        (name for name in native_screens(rep) if name.casefold() == same), wanted)}


SPECS = (
    toggle("onoff", SWITCH, "value"),
    *volume(AUDIO),
    _key("channel_up", "KEY_CHUP"),
    _key("channel_down", "KEY_CHDOWN"),
    choice("localthings_tv_input", INPUT, CURRENT, modes, NO_INPUT,
           also_moves=(CONTENT, CHANNEL)),
    choice("localthings_tv_sound_mode", SOUND, CURRENT, modes),
    choice("localthings_tv_picture_mode", PICTURE, CURRENT, modes),
    Spec(capability="localthings_tv_channel", href=CHANNEL, read=_channel,
         also_moves=(CONTENT, INPUT)),
    Spec(capability="localthings_tv_app", href=CONTENT,
         read=lambda rep, _r: (running_app(rep) or ("", ""))[1]),
)

REGISTRY = Registry(
    name="tv",
    device_class="tv",
    driver="tv",
    specs=SPECS,
    titles={"en": "TV", "ko": "TV"},
)
