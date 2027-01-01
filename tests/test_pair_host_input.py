"""The manual-address field in the pairing view.

The network sweep does not find every appliance, so typing an address by hand is the
path that always works — and the field now prefills everything but the last octet
from the Homey's own subnet.

These are static checks on the view, because the logic is JavaScript that no Python
test can execute. That is a real limit: they prove the wiring exists and the driver
supplies what it needs, not that the browser does the right thing. The parts worth
guarding are the ones that fail silently — a prefix nothing sets, a validator nothing
calls, a string in one language only. What the field makes of an address is run for
real, in tests/test_other_subnet.py.
"""

import ast
import json
import re
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).parent.parent
VIEW = APP_ROOT / "drivers/appliance/pair/configure.html"
DRIVER = APP_ROOT / "lib/appliance/driver.py"


@pytest.fixture(scope="module")
def view() -> str:
    return VIEW.read_text()


@pytest.fixture(scope="module")
def strings(view: str) -> dict:
    """STRINGS.en and STRINGS.ko keys, read out of the view's script block."""
    out = {}
    for lang in ("en", "ko"):
        block = re.search(rf"\n[ \t]*{lang}: \{{\n(.*?)\n[ \t]*\}},\n", view, re.DOTALL)
        assert block, f"no STRINGS.{lang}"
        out[lang] = set(re.findall(r"^\s*(\w+):", block.group(1), re.MULTILINE))
    return out


# --- the driver has to supply the subnet ----------------------------------


def test_get_state_reports_a_subnet():
    """The prefix comes from the driver; the view cannot work it out. If this key is
    dropped the field silently falls back to asking for a whole address."""
    tree = ast.parse(DRIVER.read_text())
    handler = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_on_get_state"
    )
    returned = [
        key.value
        for node in ast.walk(handler)
        if isinstance(node, ast.Dict)
        for key in node.keys
        if isinstance(key, ast.Constant)
    ]
    assert "subnet" in returned, returned


def test_subnet_detection_failure_cannot_block_pairing():
    """local_subnet touches a socket. Pairing must survive it raising."""
    source = DRIVER.read_text()
    handler = source[source.index("async def _on_get_state"):]
    handler = handler[:handler.index("def _paired_identity")]
    assert "local_subnet()" in handler
    assert "except Exception" in handler, "subnet detection is not guarded"
    assert 'subnet = ""' in handler, "no fallback when detection fails"


# --- the view has to use it ------------------------------------------------


def test_the_view_stores_the_subnet_it_is_given(view):
    assert "state.subnet" in view, "get_state's subnet is never read"
    assert re.search(r"SUBNET\s*=\s*String\(", view), "SUBNET is never assigned"


def test_the_subnet_is_applied_before_the_strings_are_painted(view):
    """applyStrings fills the field in, so it has to run after SUBNET is set.
    Reversed, the field opens empty every time."""
    assigned = view.index("SUBNET = String(")
    painted = view.index("applyStrings();", assigned)
    assert assigned < painted


def test_the_octet_field_is_focused_when_the_manual_step_opens(view):
    """The prefix is already filled in; the caret belongs in the only field left."""
    handler = view[view.index("'btn-manual'"):]
    handler = handler[:handler.index("addEventListener('keydown'")]
    assert "focus()" in handler


# --- address resolution ---------------------------------------------------


def test_resolved_host_is_what_connect_uses(view):
    """connect() must not read the raw field: with a prefix shown, the field holds
    an octet and probing '185' would fail with a confusing message."""
    body = view[view.index("function connect()"):]
    body = body[:body.index("H.emit('probe'")]
    assert "resolvedHost()" in body
    assert "getElementById('host').value" not in body, (
        "connect() reads the field directly, bypassing the prefix"
    )


# --- strings ---------------------------------------------------------------


@pytest.mark.parametrize("key", ["hostNoteOctet", "hostNoteFull", "badHost",
                                 "manual", "manualHint"])
def test_every_new_string_exists_in_both_languages(strings, key):
    for lang in ("en", "ko"):
        assert key in strings[lang], f"{key} missing from STRINGS.{lang}"


def test_both_host_notes_are_reachable(view):
    """One is for the field that opens filled in, the other for the empty one. A
    branch that only ever picks one leaves the other dead."""
    assert re.search(r"SUBNET \? t\('hostNoteOctet'\) : t\('hostNoteFull'\)", view)


def test_manual_entry_is_a_button_not_a_link(view):
    """It used to be a line of small print. The sweep misses appliances often
    enough that this is the reliable path, and it should look like one."""
    assert re.search(r'<button id="btn-manual"', view)
    assert not re.search(r'<a[^>]*id="btn-manual"', view)


def test_the_manual_hint_says_the_scan_is_not_exhaustive(strings, view):
    """The wording is the point: a user who believes the scan is authoritative
    concludes the appliance is unsupported."""
    en = re.search(r"manualHint: '([^']*)'", view).group(1)
    assert "does not find every appliance" in en, en


def test_the_locale_files_are_untouched_by_this(view):
    """These strings live in the view, not in locales/*.json — the view resolves the
    UI language itself. Asserted so a later edit does not split them across both."""
    for lang in ("en", "ko"):
        locale = json.loads((APP_ROOT / f"locales/{lang}.json").read_text())
        flat = json.dumps(locale)
        assert "hostNoteOctet" not in flat
        assert "badHost" not in flat


# --- duplicate device names -----------------------------------------------


def test_the_driver_can_see_existing_names_and_disambiguates():
    """Homey does not dedupe duplicate device names, and a device cannot rename
    itself — there is no set_name in the SDK — so the driver has to do it."""
    source = DRIVER.read_text()
    assert "_taken_names" in source
    assert "_unique_name" in source
    assert "get_name()" in source, "existing names are never read"


def test_only_a_collision_gets_a_suffix():
    """Someone with one air conditioner should not have to look at a number."""
    source = DRIVER.read_text()
    body = source[source.index("def _unique_name"):]
    body = body[:body.index("async def _on_resolve_name")]
    assert "if base not in taken:" in body
    assert "return base" in body


def test_the_suffix_search_is_bounded():
    """An unbounded loop here would hang pairing rather than fail it."""
    source = DRIVER.read_text()
    body = source[source.index("def _unique_name"):]
    body = body[:body.index("async def _on_resolve_name")]
    assert "range(2," in body


def test_the_name_is_resolved_when_the_device_is_created_not_when_found():
    """Discovery builds every payload while scanning, before anything exists, so
    four identical appliances in one sweep would all carry the same name."""
    driver = DRIVER.read_text()
    assert 'set_handler("resolve_name"' in driver

    view = VIEW.read_text()
    add = view[view.index("function addDiscovered"):]
    # To the end of the function, not a fixed slice — a comment long enough to push
    # the call past an arbitrary cutoff would make this pass or fail by accident.
    add = add[:add.index("\n  }")]
    assert "resolveName(" in add
    assert "createDevice(entry.device)" not in add, (
        "the discovery path still creates with the scan-time payload"
    )


def test_a_failed_name_lookup_does_not_block_the_add():
    """The payload already carries a usable name; a round trip that fails must not
    cost the user the device."""
    view = VIEW.read_text()
    body = view[view.index("function resolveName"):]
    body = body[:body.index("function connect()")]
    assert ".catch(" in body
    assert "return device" in body
