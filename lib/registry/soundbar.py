"""Soundbars (`oic.d.networkaudio`).

Ported from the reference's `registry/capabilities/soundbar.py` and its dumps of an
HW-S61B, Q700C, Q850A, Q935GF and Q935GH, with the two Q990H settings its owner
confirmed there. None of them was ever connected to this app.

Left out, because the reference has not seen the write take effect or nobody asked:
the equalizer and channel levels, audio sync, shuffle and repeat, auto power down, and
the remote keys a bar lists for the TV. docs/BACKLOG.md has the list.
"""

from .av import NOTHING, choice, path, toggle, volume
from .base import Registry, Spec

PREFIX = "x.com.samsung.networkaudio."
ROOT = "/sec/networkaudio/"

SWITCH = ROOT + "switch/binary"
AUDIO = ROOT + "audio"
MODE = ROOT + "mode"
SOUND_MODE = ROOT + "soundmode"
STATUS = ROOT + "playback"
TONE = ROOT + "tone"
WOOFER = ROOT + "woofer"
ADVANCED = ROOT + "advancedaudio"
SOUND_SETTING = ROOT + "av/soundsetting"
REAR = ROOT + "surroundspeaker"

# SmartThings' media resources, which a bar serves in one of two places.
MEDIA_LAYOUTS = ("/capability/{}/main/0", ROOT + "av/{}")

INPUTS = {
    "arc": {"en": "TV (ARC/eARC)", "ko": "TV (ARC/eARC)"},
    "hdmi1": {"en": "HDMI", "ko": "HDMI"},
    "optical": {"en": "Optical / D.IN", "ko": "광 입력 / D.IN"},
    "bt": {"en": "Bluetooth", "ko": "블루투스"},
    "wifiidle": {"en": "Wi-Fi", "ko": "Wi-Fi"},
    # Reported while streaming over Wi-Fi (HW-Q935GF and GH).
    "": {"en": "Not reported", "ko": "알 수 없음"},
}
SOUND_MODES = {
    "standard": {"en": "Standard", "ko": "표준"},
    "surround": {"en": "Surround", "ko": "서라운드"},
    "game": {"en": "Game", "ko": "게임"},
    "game pro": {"en": "Game Pro", "ko": "게임 프로"},
    "adaptive sound": {"en": "Adaptive Sound", "ko": "어댑티브 사운드"},
    "AI adaptive sound": {"en": "AI Adaptive Sound", "ko": "AI 어댑티브 사운드"},
    "music": {"en": "Music", "ko": "음악"},
    "DTS Virtual:X": {"en": "DTS Virtual:X", "ko": "DTS Virtual:X"},
}
REAR_POSITIONS = {
    "Rear": {"en": "Rear", "ko": "뒤"},
    "Front": {"en": "Front", "ko": "앞"},
}

# The status and the track belong to a stream, and stay as they were when the bar plays
# one of these instead (reference `media_player.py`).
_WIRED = ("hdmi", "optical", "d.in", "aux", "arc")


def _listed(field: str, labels: dict):
    def offered(rep: dict) -> dict:
        values = rep.get(field)
        if not isinstance(values, list):
            return {}
        return {value: labels.get(value, {}).get("en", value)
                for value in values if isinstance(value, str) and value}
    return offered


def _streaming(resources: dict) -> bool:
    mode = (resources.get(MODE) or {}).get("mode")
    return not str(mode or "").lower().startswith(_WIRED)


def _playing(rep: dict, resources: dict) -> bool | None:
    status = (resources.get(STATUS) or {}).get(PREFIX + "status")
    if not isinstance(status, str):
        modes = rep.get("modes")
        status = {"play": "PLAYING"}.get(modes[0]) if modes else None
    if status is None and "modes" not in rep:
        return None
    return status == "PLAYING" and _streaming(resources)


def _media(pattern: str) -> tuple[Spec, ...]:
    playback = pattern.format("mediaPlayback")
    skip = pattern.format("mediaTrackControl")
    track = pattern.format("audioTrackData")

    def command(capability, mode):
        return Spec(
            capability=capability, href=skip, read=lambda _rep, _r: None,
            write=lambda _value, _rep: (path(skip), {"modes": [mode]}), relative=True)

    def text(capability, field):
        def read(rep, resources):
            value = rep.get(field)
            if not isinstance(value, str):
                return None
            return value if _streaming(resources) else ""
        return Spec(capability=capability, href=track, read=read, also_moves=(MODE,))

    return (
        Spec(capability="speaker_playing", href=playback, read=_playing,
             write=lambda value, _rep: (
                 path(playback), {"modes": ["play" if value else "pause"]}),
             also_moves=(STATUS, MODE)),
        command("speaker_prev", "previous"),
        command("speaker_next", "next"),
        text("speaker_track", "title"),
        text("speaker_artist", "artist"),
    )


def _whole(value) -> int | None:
    return value if type(value) is int else None


def _level(capability: str, href: str, field: str, low: int, high: int,
           exists=lambda _rep: True) -> Spec:
    """A whole number. The ranges are the SmartThings plugin's (reference)."""
    return Spec(
        capability=capability, href=href,
        read=lambda rep, _r: _whole(rep.get(PREFIX + field)),
        write=lambda value, _rep: (
            path(href), {PREFIX + field: min(max(round(float(value)), low), high)}),
        exists=lambda rep, _r: _whole(rep.get(PREFIX + field)) is not None and exists(rep))


def _switch(capability: str, href: str, field: str, unless=None) -> Spec:
    """A setting held as 0 or 1. Anything below means that the bar has no such setting,
    or not in the sound mode it is in."""

    def read(rep, resources):
        value = _whole(rep.get(field))
        if value not in (0, 1) or (unless and unless(resources)):
            return None
        return value == 1

    return Spec(
        capability=capability, href=href, confirm=True, read=read,
        write=lambda value, _rep: (path(href), {field: int(bool(value))}),
        exists=lambda rep, resources: read(rep, resources) is not None)


def _moved(field: str):
    """Newer bars hold this in `av/soundsetting`, and that one counts when both do."""
    return lambda resources: _whole(
        (resources.get(SOUND_SETTING) or {}).get(field)) in (0, 1)


SPECS = (
    toggle("onoff", SWITCH, "value"),
    *volume(AUDIO),
    choice("localthings_soundbar_input", MODE, "mode",
           _listed("supportedModes", INPUTS), INPUTS),
    choice("localthings_soundbar_sound_mode", SOUND_MODE, PREFIX + "soundmode",
           _listed(PREFIX + "supportedSoundmode", SOUND_MODES), SOUND_MODES),
    *(spec for pattern in MEDIA_LAYOUTS for spec in _media(pattern)),
    # Only with a subwoofer connected. The bar drops that connection in standby.
    _level("localthings_soundbar_woofer", WOOFER, "woofer", -12, 6,
           lambda rep: rep.get(PREFIX + "connection") == "on"),
    _level("localthings_soundbar_bass", TONE, "bass", -6, 6),
    _level("localthings_soundbar_treble", TONE, "treble", -6, 6),
    _switch("localthings_soundbar_night_mode", ADVANCED, PREFIX + "nightmode"),
    _switch("localthings_soundbar_voice_enhance", ADVANCED, PREFIX + "voiceamplifier"),
    _switch("localthings_soundbar_active_voice", SOUND_SETTING, "activevoiceamplifier"),
    _switch("localthings_soundbar_active_voice", ROOT + "activeVoiceAmplifier",
            PREFIX + "activeVoiceAmplifier", unless=_moved("activevoiceamplifier")),
    _switch("localthings_soundbar_spacefit", SOUND_SETTING, "spacefitsound"),
    _switch("localthings_soundbar_spacefit", ROOT + "spacefitSound",
            PREFIX + "spacefitSound", unless=_moved("spacefitsound")),
    choice("localthings_soundbar_rear_position", REAR, PREFIX + "currentRearPosition",
           lambda rep: {k: v for k, v in _listed(
               PREFIX + "rearPositionList", REAR_POSITIONS)(rep).items()
               if k.lower() != NOTHING}, REAR_POSITIONS),
)

REGISTRY = Registry(
    name="soundbar",
    device_class="speaker",
    driver="soundbar",
    specs=SPECS,
    titles={"en": "Soundbar", "ko": "사운드바"},
)
