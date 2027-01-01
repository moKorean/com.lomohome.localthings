"""The support report, and what must never be in it.

The report exists so an unsupported appliance can be mapped from its own /device/0
rather than from a guess. It is put on the user's clipboard for pasting into a public
issue tracker, so a redaction that silently stops matching would publish the serial
number of someone's appliance. Nothing about that failure is visible — the report
still looks complete — so it is asserted against real captured dumps.
"""

import contextlib
import json
from pathlib import Path

import pytest

from lib import support

FIXTURES = Path(__file__).parent / "fixtures"
DUMPS = sorted(FIXTURES.glob("*.json"))


def _resources(path: Path) -> dict:
    loaded = json.loads(path.read_text())
    # Two fixture shapes exist: a bare {href: rep} map and one wrapped with metadata.
    return loaded.get("resources", loaded) if isinstance(loaded, dict) else {}


def test_there_are_dumps_to_check():
    """A glob that matches nothing would make every test below pass vacuously."""
    assert DUMPS, "no fixtures found"


# Field name -> why it must not reach a public issue tracker. Every entry was found in
# a real dump; the count is asserted non-empty per fixture so a rename cannot quietly
# turn these checks into no-ops.
MUST_REDACT = {
    "serialnum": "the appliance's serial number, which is also its Homey device id",
    "serialnumoption": "a second serial field on air conditioners",
    "serial": "a bare serial field",
    "otnduid": "a per-unit update identifier",
    "macaddressble": "the unit's Bluetooth MAC",
    "macaddresswifi": "the unit's Wi-Fi MAC",
    "deviceid": "an identifier of a device paired to the appliance",
    "connectedapssid": "the name of the user's wireless network",
}


@pytest.mark.parametrize("path", DUMPS, ids=lambda p: p.stem)
def test_every_identifying_field_in_a_real_dump_is_redacted(path):
    resources = _resources(path)
    redacted = support.redact(resources)

    found = 0
    for href, rep in resources.items():
        if not isinstance(rep, dict):
            continue
        for field, value in rep.items():
            tail = field.rsplit(".", 1)[-1].lower()
            if tail not in MUST_REDACT or value in (None, "", [], {}):
                continue
            found += 1
            assert redacted[href][field] == support.REDACTED, (
                f"{href}.{field} is {MUST_REDACT[tail]} and was not redacted"
            )
    assert found, f"{path.stem} contained none of these fields — check the names"


@pytest.mark.parametrize("path", DUMPS, ids=lambda p: p.stem)
def test_the_report_is_valid_json_and_keeps_the_resources(path):
    resources = _resources(path)
    parsed = json.loads(support.report(resources, model="M", port=49154))
    assert parsed["model"] == "M"
    assert parsed["port"] == 49154
    assert parsed["resource_count"] == len(resources)
    assert set(parsed["resources"]) == set(resources), "hrefs must all be present"


@pytest.mark.parametrize("path", DUMPS, ids=lambda p: p.stem)
def test_field_names_and_supported_value_lists_are_preserved(path):
    """These are the whole point of the report. Redacting them would leave a dump
    that looks fine and is useless — the exact failure the hood suffered."""
    resources = _resources(path)
    redacted = support.redact(resources)
    for href, rep in resources.items():
        if not isinstance(rep, dict):
            continue
        assert set(redacted[href]) == set(rep), f"{href} lost or gained a field"
        for field, value in rep.items():
            if isinstance(value, list) and "supported" in field.lower():
                assert redacted[href][field] == value, f"{href}.{field} was altered"


def test_model_number_keeps_the_routing_token_and_drops_the_board_id():
    """Routing keys on the first segment, so it must survive; the trailing board id
    is per-unit and must not."""
    rep = {"/information/vs/0": {
        "x.com.samsung.da.modelNum":
            "AHD-WW-TP1-22-COMMON|20174352|7800006B001947C22F00090001010000",
    }}
    out = support.redact(rep)["/information/vs/0"]["x.com.samsung.da.modelNum"]
    assert out.startswith("AHD-WW-TP1-22-COMMON|20174352|")
    assert "7800006B001947C22F00090001010000" not in out
    assert support.REDACTED in out


@pytest.mark.parametrize(
    "field",
    ["x.com.samsung.da.serialNum", "x.com.samsung.da.otnDUID",
     "x.com.samsung.da.deviceId", "serialNumber", "mac", "macAddress", "di"],
)
def test_every_unit_identifier_spelling_is_redacted(field):
    out = support.redact({"/r": {field: "SOMETHING-IDENTIFYING"}})
    assert out["/r"][field] == support.REDACTED, field


def test_identifiers_nested_in_lists_are_redacted():
    """`/personality/presence/vs/0` carries device ids inside a list of dicts, so a
    shallow pass over the top-level fields would miss them."""
    rep = {"/personality/presence/vs/0": {"x.com.samsung.da.items": [
        {"x.com.samsung.da.id": "0", "x.com.samsung.da.deviceId": "ABC123"},
    ]}}
    item = support.redact(rep)["/personality/presence/vs/0"]["x.com.samsung.da.items"][0]
    assert item["x.com.samsung.da.deviceId"] == support.REDACTED
    assert item["x.com.samsung.da.id"] == "0", "row indexes are not identifiers"


def test_empty_identifier_fields_are_left_alone():
    """Marking an already-empty field as redacted would suggest something was hidden
    when nothing was there."""
    out = support.redact({"/r": {"x.com.samsung.da.serialNum": ""}})
    assert out["/r"]["x.com.samsung.da.serialNum"] == ""


def test_redact_does_not_mutate_its_input():
    original = {"/r": {"x.com.samsung.da.serialNum": "KEEPME"}}
    support.redact(original)
    assert original["/r"]["x.com.samsung.da.serialNum"] == "KEEPME"


def test_the_host_address_is_not_in_the_report():
    """Where an appliance sits on someone's network is of no use in an issue."""
    text = support.report({"/r": {"x": "y"}}, model="M", port=49154)
    assert "192.168" not in text
    assert "host" not in json.loads(text)


def test_the_board_id_is_dropped_wherever_the_model_string_is_repeated():
    """`/information/vs/0` carries it again in each software row's description, and a
    user found theirs still in the report they were about to paste (issue #9)."""
    board = "7800006B001947C22F00090001010000"
    rep = {"/information/vs/0": {"x.com.samsung.da.items": [
        {"x.com.samsung.da.description": f"DA_WM_TP1_21_COMMON|20313841|{board}"}]}}
    text = json.dumps(support.redact(rep))
    assert board not in text
    assert "DA_WM_TP1_21_COMMON|20313841|" in text


def test_a_board_id_with_a_version_after_it_is_dropped_too():
    board = "20010001001A2342DAC30296009B0300"
    text = support.redact(f"AWM-WW-AID-26-ONEBODY|80014641|{board}(VER:B121)")
    assert text == f"AWM-WW-AID-26-ONEBODY|80014641|{support.REDACTED}(VER:B121)"


def test_an_ocf_credential_is_redacted():
    rep = {"/oic/sec/cred": {"creds": [{"credid": 1, "privatedata": {"data": "SECRET"}}]}}
    assert "SECRET" not in json.dumps(support.redact(rep))


def test_a_pipe_separated_log_is_not_mistaken_for_a_model_string():
    log = "DrumCleanLog_2023-04-02T08:08:55|2023-10-02T03:38:19|2024-05-26T03:25:10"
    rep = {"/course/vs/0": {"x.com.samsung.da.options": [log]}}
    assert support.redact(rep) == rep


@pytest.mark.parametrize("field", [
    "x.com.samsung.ssid", "wifiPassword", "x.com.samsung.da.rmPincode", "pskKey",
    "voice.provisioning.deviceinfo.accesstoken", "x.com.samsung.da.loginId", "n",
    "x.com.samsung.tv.zipcode",
])
def test_credentials_and_account_data_are_redacted(field):
    assert support.redact({"/r": {field: "SECRET"}})["/r"][field] == support.REDACTED


def test_a_resource_named_for_a_secret_still_shows_its_fields():
    rep = {"/rm/pincode/vs/0": {"x.com.samsung.da.pincode": "1234", "length": 4}}
    assert support.redact(rep) == {
        "/rm/pincode/vs/0": {"x.com.samsung.da.pincode": support.REDACTED, "length": 4}}


@pytest.mark.parametrize("document", [
    '{"ap": [{"name": "x", "password": "hunter2"}]}',
    '{"ap": [{"name": "x", "password": "hunter2"',      # cut off mid-document
    '{"ap": [{"tnn": "home", "cd": "hunter2"',
])
def test_a_json_document_inside_a_string_is_searched_too(document):
    assert "hunter2" not in json.dumps(support.redact({"/r": {"blob": document}}))


def test_addresses_are_recognised_by_their_shape():
    text = json.dumps(support.redact({"/r": {
        "a": "seen aa:bb:cc:dd:ee:ff", "b": "owner someone@example.com", "v": "fw@1.0.3"}}))
    assert "aa:bb" not in text and "example.com" not in text and "fw@1.0.3" in text


# --- soundbars and TVs --------------------------------------------------------

AV_DUMPS = sorted(
    path for kind in ("soundbar", "tv")
    for path in (Path(__file__).parent.parent.parent / "localthings-reference" / "tests"
                 / "fixtures").glob(f"{kind}_*_device.json"))
# What the reference blanked in its dumps without it naming a unit, a home or a person.
HARMLESS = {
    "country", "countrycode", "language", "modelid", "swmodel", "thingversion", "year",
    "category", "vendorcode", "mnid", "setupid", "infolinkversion", "ambientsupport",
    "onsupport", "paneltime", "devicetype", "msosource", "msotype", "setupstatus",
    "supportcommands", "version", "timestamp", "expirytime", "seriallogsetting", "subca",
    "currenttime", "starttime", "endtime", "number", "entrylimit", "keyboardeventtype",
    "keyboardinputtype", "multiline", "returnkeydisabled", "texteventtype", "ch",
    "connectiontype", "frequency", "rssi", "wifidirectch",
    "id",                               # of the weather a TV shows
    "bm", "em", "lem", "pm", "wm",      # radio addresses, told by their shape instead
}


def _blanked(value, key=""):
    """The names of the fields that still hold the reference's own marker."""
    if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
        with contextlib.suppress(ValueError):
            value = json.loads(value)
    if isinstance(value, dict):
        for name, item in value.items():
            yield from _blanked(item, str(name).rsplit(".", 1)[-1].lower())
    elif isinstance(value, list):
        for item in value:
            yield from _blanked(item, key)
    elif isinstance(value, str) and "**REDACTED**" in value:
        yield key


@pytest.mark.skipif(not AV_DUMPS, reason="reference checkout not present")
def test_whatever_the_reference_hides_of_a_soundbar_or_tv_is_hidden_here():
    found = 0
    for path in AV_DUMPS:
        resources = {row["href"]: row["rep"] for row in json.loads(path.read_text())["device0"]}
        found += len(list(_blanked(resources)))
        left = set(_blanked(support.redact(resources))) - HARMLESS
        assert not left, (path.stem, left)
    assert found > 100


@pytest.mark.parametrize("resource", [
    {"x.com.samsung.networkaudio.soundFrom": {"connectionType": "bt", "name": "SECRET",
                                              "ip": "SECRET", "groupName": "SECRET"}},
    {"x.com.samsung.networkaudio.name": "SECRET"},
    {"x.com.samsung.alexa.product_dsn": "SECRET"},
    {"x.com.samsung.mde.addressinfo": {"wifi": "SECRET", "p2p": "SECRET"}},
    {"x.com.samsung.tv.text": "SECRET"},
    {"x.com.samsung.tv.title": "SECRET", "x.com.samsung.tv.subtitle": "SECRET"},
    {"dn": "SECRET"},
    {"title": "SECRET", "artist": "SECRET", "album": "SECRET", "trackUri": "SECRET"},
    {"title": "SECRET", "description": "SECRET", "episode": ""},
    {"x.com.samsung.rsd": '{"bm": "a0:b1:c2:d3", "wifimac": "SECRET'},
])
def test_what_names_a_person_or_a_habit_is_hidden(resource):
    shown = json.dumps(support.redact(resource))
    assert "SECRET" not in shown and "a0:b1" not in shown


def test_a_name_that_is_no_connection_stays():
    """`name` is also what a mode or a course is called."""
    rows = {"items": [{"name": "Cotton", "id": "1"}], "title": "Eco"}
    assert support.redact(rows) == rows
