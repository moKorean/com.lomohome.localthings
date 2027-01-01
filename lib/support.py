"""Build the report a user sends when an appliance is not supported yet.

Adding support for an appliance type needs its /device/0: the resource paths, the
field names, and the advertised value lists. Guessing those instead produced a range
hood that paired and then controlled nothing, because every guessed name missed.

What it does not need is which particular unit it came from. A serial number is the
appliance's identity and it feeds the Homey device id; there is no reason for it to
travel to an issue tracker, so it is replaced before the report is ever shown. The
redaction happens here rather than in the view because a webview is the wrong place
to be trusted with it, and because it needs testing.
"""

import json
import re

# Fields naming one unit or one household rather than one model, taken from every
# resource dump available rather than from what sounded plausible: an earlier version
# of this list matched `macaddress` exactly and so missed the real field names,
# `macaddressBLE` and `macaddressWiFi`, and had no entry at all for
# `connectedApSsid` — which is the name of the user's wireless network.
#
# Prefixes, because the vendor suffixes its own fields (serialNum, serialNumOption).
# Exact matches only where a prefix would swallow unrelated fields: `mac` as a prefix
# would take `machineState`.
_UNIT_FIELD_PREFIXES = (
    "serialnum",     # serialNum, serialNumOption
    "serialnumber",
    "macaddress",    # macaddressBLE, macaddressWiFi
    "otnduid",
    "connectedapssid",
)
_UNIT_FIELD_EXACT = (
    "serial",
    "mac",
    "deviceid",
    "ipaddress",
    "uuid",
    "di",
    # The rest arrived with the 2027-01-01 reference sync. `n` is a device's owner-set
    # name and `dn` the same again, `tnn`/`cd` are wificonf's network name and
    # passphrase, and the others are a soundbar's group and nearby speakers, named by
    # their owners.
    "n",
    "dn",
    "tnn",
    "cd",
    "nick",
    "groupname",
    "mastername",
    "masterdi",
    "rmd",
    "sn",
    "dsn",
    "udn",
    "city",
    "zipcode",
    "ipv4",
    "ipv6",
    "ip",
    "masteruuid",
    "targetdi",
    "easysetupdi",
    "laststatus",
    "connectioninfo",
    "hubeui",
    # A soundbar or TV: the platform id, its radios (see also the "mac" ending below),
    # and what says which cable service and account it is set up for.
    "pi",
    "piid",
    "bleaddr",
    "mbrname",
    "headendid",
    "lineupid",
    "msoid",
    "msoname",
    "providername",
    "mobileid",
    "inputname",
    "bixbyserviceid",
    "mapuuid",
    "logid",
    "sessionid",
    "addressinfo",       # all four radios of a TV, as {wifi, bt, ble, p2p}
)
# What somebody watches or types, under the TV's own prefix.
_TV_PRIVATE = ("title", "subtitle", "text", "thumbnailpath", "thumbnail")
# A soundbar lists what was connected to it, often a phone named after its owner.
_CONNECTION_ROW = ("name", "ip", "groupname")
# What is playing, in resources whose fields have no prefix to tell them by.
_MEDIA_MARKS = ("trackUri", "trackDescription", "episode")
_MEDIA_ROW = ("title", "artist", "album", "station", "trackuri", "trackdescription",
              "thumbnail", "description", "author", "season", "episode")

# Matched anywhere in the field name: credentials and account data, where missing a
# new spelling costs the user far more than hiding one field costs a report. A
# wificonf resource lists nearby networks with their passphrases in the clear
# (reference #1117), and a `/rm/pincode/vs/0` holds a remote-management PIN.
# An owner key is covered by its own name, `psk` and `credential`,
# and by `privatedata`, which is where `/oic/sec/cred` puts it.
_SENSITIVE_SUBSTRINGS = (
    "password",
    "passphrase",
    "passwd",
    "passcode",
    "passkey",
    "pwd",
    "psk",
    "owner_key",
    "owner_identity",
    "owneruuid",
    "privatekey",
    "private_key",
    "credential",
    "privatedata",
    "secret",
    "devicecert",
    "pincode",
    "token",
    "login",
    "account",
    "email",
    "userid",
    "deviceid",
    "duid",
    "tglogid",
    "ssid",
    "ssolist",
    "tvtomobile",
    "userprofile",
    "avsauthinfo",
    "code_challenge",
)

# Deliberately kept: modelId, micomModelId, diagMnid, diagSetupid and diagTsId name
# the model or its service endpoints, not the unit, and are useful when adding support.
# `id` is a row index inside a list. `timezoneid` says nothing a locale does not.

REDACTED = "<redacted>"

# modelNum is 'MODEL-TOKEN|productCode|boardId'. The token is what routing needs and
# the product code is per-model, but the trailing board id is per-unit.
#
# Matched on the value's shape as well as on the field name. `modelNum` was the only
# field covered, and `/information/vs/0` repeats the whole string in `description` of
# its items[], where a user found theirs still in the report (issue #9). The shape is
# strict about the last segment opening with a run of hex, which one-body washers follow
# with `(VER:B121)(DATE:…)`, because a washer's DrumCleanLog
# option is pipe-separated too and that one is worth reading.
_MODEL_NUM = re.compile(r"^([^|]*\|[^|]*\|).+$")
_BOARD_STRING = re.compile(r"^([^|]*\|[^|]*\|)[0-9A-Fa-f]{16,}(?=\(|$)")

# Two identifiers worth recognising wherever they land, because some resources carry
# a JSON document inside one string and its keys are not the ones above.
# With colons four pairs are enough, as in the reference.
_MAC_VALUE = re.compile(
    r"\b(?:(?:[0-9a-fA-F]{2}[:-]){5}|(?:[0-9a-fA-F]{2}:){3,4})[0-9a-fA-F]{2}\b")
_EMAIL_VALUE = re.compile(r"[\w.+-]+@(?:[\w-]+\.)+[A-Za-z]{2,}\b")
# For an embedded document too damaged to parse.
_EMBEDDED_SECRET = re.compile(
    rf'("(?:[^"]*(?:{"|".join(_SENSITIVE_SUBSTRINGS)})[^"]*'
    rf'|[^"]*mac|[^"]*_(?:dsn|sn)|(?:[^"]*\.)?(?:{"|".join(_UNIT_FIELD_EXACT)}))"\s*:\s*)'
    r'(?:"(?:[^"\\]|\\.)*"?|[^\s",}\]]+)',
    re.IGNORECASE,
)


def _is_unit_field(name: str) -> bool:
    lowered = str(name).lower()
    if lowered.startswith("/"):
        return False      # a resource path: what it holds is judged field by field
    tail = lowered.rsplit(".", 1)[-1]
    return (
        tail in _UNIT_FIELD_EXACT
        or tail.startswith(_UNIT_FIELD_PREFIXES)
        or tail.endswith(("mac", "_dsn", "_sn"))    # wifimac, zigbeeMac, product_dsn
        or lowered.endswith("networkaudio.name")
        or (".samsung.tv." in lowered and tail in _TV_PRIVATE)
        or any(part in lowered for part in _SENSITIVE_SUBSTRINGS)
    )


def _redact_text(text: str) -> str:
    if text.lstrip()[:1] in ("{", "["):
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            text = _EMBEDDED_SECRET.sub(rf'\g<1>"{REDACTED}"', text)
        else:
            cleaned = redact(parsed)
            if cleaned != parsed:
                text = json.dumps(cleaned, ensure_ascii=False)
    text = _BOARD_STRING.sub(rf"\g<1>{REDACTED}", text)
    return _EMAIL_VALUE.sub(REDACTED, _MAC_VALUE.sub(REDACTED, text))


def redact(value):
    """Deep copy of `value` with per-unit identifiers replaced."""
    if isinstance(value, dict):
        out = {}
        row = (_CONNECTION_ROW if "connectionType" in value else ()) + (
            _MEDIA_ROW if any(mark in value for mark in _MEDIA_MARKS) else ())
        for key, item in value.items():
            if _is_unit_field(key) or str(key).lower() in row:
                out[key] = REDACTED if item not in (None, "", [], {}) else item
            elif str(key).rsplit(".", 1)[-1].lower() == "modelnum" and isinstance(item, str):
                out[key] = _MODEL_NUM.sub(rf"\g<1>{REDACTED}", item)
            else:
                out[key] = redact(item)
        return out
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def report(resources: dict, *, model: str, port=None, app_version=None) -> str:
    """The text a user copies into a support request.

    JSON rather than prose: whoever adds the type needs to read it as data, and a
    hand-summarised dump loses exactly the field names that matter. The host address
    is deliberately absent — it says where the appliance is on someone's network and
    is of no use in an issue.
    """
    body = {
        "model": model,
        "port": port,
        "app_version": app_version,
        "resource_count": len(resources or {}),
        "note": (
            "Per-unit identifiers (serial number, device ids) are replaced with "
            f"{REDACTED!r}. Everything needed to add support is kept."
        ),
        "resources": redact(resources or {}),
    }
    return json.dumps(body, ensure_ascii=False, indent=2, sort_keys=True)
