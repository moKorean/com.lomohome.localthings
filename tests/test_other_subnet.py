"""An appliance on a subnet other than the Homey's (issue #20).

The address field showed the Homey's own subnet as a fixed prefix and asked phones for
a keypad without a dot, so nothing on the page let an owner type another one. Behind
the field, a search looked at the Homey's subnet only, and two appliances with the same
last number on different subnets were given the same source port.

The views' own functions are run here with node, which the CI image and every Homey
developer's machine have.
"""

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from lib import discovery, probe
from tests.test_advertised_port import device_module, driver_module  # noqa: F401

ROOT = Path(__file__).parent.parent
PAIR = ROOT / "drivers/appliance/pair/configure.html"
REPAIR = ROOT / "drivers/appliance/repair/reconnect.html"
OWN = ("192.168.1", "192.168.1.10")


@pytest.fixture(autouse=True)
def own_subnet(monkeypatch):
    monkeypatch.setattr(discovery, "local_subnet", lambda *_: OWN)


def _functions(view: Path, *names) -> str:
    text = view.read_text()
    return "\n".join(
        re.search(rf"^  function {name}\(.*?^  \}}$", text, re.S | re.M).group(0)
        for name in names)


def _resolve(view: Path, typed: str, subnet: str = "192.168.1"):
    """What the view would connect to for `typed`: an address, "" or None if refused."""
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    script = f"""
      var SUBNET = {json.dumps(subnet)};
      var field = {{ value: {json.dumps(typed)} }};
      var document = {{ getElementById: function () {{ return field; }} }};
      {_functions(view, "normalizeTyped", "resolvedHost", "validHost")}
      var host = resolvedHost();
      console.log(JSON.stringify(!host ? '' : validHost(host) ? host : null));
    """
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("typed, host", [
    ("192.168.2.40", "192.168.2.40"),
    (" 192.168.2.40 ", "192.168.2.40"),
    ("192,168,2,40", "192.168.2.40"),     # some phones offer a comma for the dot
    ("10.0.0.255", "10.0.0.255"),         # not our subnet, so not ours to judge
    ("192.168.1.90", "192.168.1.90"),
    ("90", "192.168.1.90"),
    (".90", "192.168.1.90"),
    ("192.168.1.", ""),                   # the field as it opens
    ("", ""),
    ("192.168.1.255", None),
    ("192.168.2", None),
    ("192.168.2.400", None),
    ("127.0.0.1", None),
    ("0.0.0.0", None),
    ("239.1.2.3", None),
    ("fridge.local", None),
])
def test_what_is_typed_while_pairing(typed, host):
    assert _resolve(PAIR, typed) == host


@pytest.mark.parametrize("typed, host", [
    ("192.168.2.40", "192.168.2.40"),
    ("192,168,2,40", "192.168.2.40"),
    ("192.168.2", None),
    ("127.0.0.1", None),
    ("", ""),
])
def test_what_is_typed_while_repairing(typed, host):
    assert _resolve(REPAIR, typed) == host


def test_a_phone_is_asked_for_a_keypad_with_a_dot():
    for view in (PAIR, REPAIR):
        field = re.search(r'<input[^>]*id="host"[^>]*>', view.read_text()).group(0)
        assert 'inputmode="decimal"' in field, view.name


def test_the_whole_address_can_be_edited():
    text = PAIR.read_text()
    assert "host-prefix" not in text, "part of the address is outside the field"
    assert "field.value = SUBNET + '.'" in text


@pytest.mark.parametrize("view", [PAIR, REPAIR])
def test_both_views_say_what_another_subnet_needs(view):
    table = view.read_text().split("var OWNER_KEY_ONLY")[0]     # which rewords some
    assert table.count("hostNoteRouting:") == 2, "one per language"


# --- the driver ------------------------------------------------------------


@pytest.mark.parametrize("typed", ["192.168.2", "192.168.2.400", "fridge.local",
                                   "127.0.0.1", "0.0.0.0", "239.1.2.3", "::1"])
def test_an_address_that_cannot_be_an_appliance_is_refused(typed):
    with pytest.raises(ValueError):
        discovery.parse_host(typed)


def test_an_address_elsewhere_is_taken():
    assert discovery.parse_host(" 192.168.2.40 ") == "192.168.2.40"


@pytest.fixture
def driver(driver_module):  # noqa: F811
    driver = object.__new__(driver_module.ApplianceDriver)
    driver.log = lambda *_: None
    return driver


@pytest.mark.parametrize("key, host, hinted", [
    ("error.probe_no_response", "192.168.2.40", True),
    ("error.probe_handshake_timeout", "192.168.2.40", True),
    ("error.probe_no_response", "192.168.1.40", False),
    ("error.probe_certificate_refused", "192.168.2.40", False),   # it was reached
])
def test_silence_from_another_subnet_says_to_check_the_router(driver, key, host, hinted):
    async def work():
        raise probe.ProbeFailure(key, host=host, detail="x")

    for language, word in (("en", "subnet"), ("ko", "서브넷")):
        outcome = asyncio.run(driver._outcome("probe", language, work))
        assert (word in outcome["error"]) is hinted


# --- after it is paired ----------------------------------------------------


def test_two_subnets_do_not_share_a_source_port():
    hosts = [f"192.168.{n}.{last}" for n in range(8) for last in (1, 90, 254)]
    for attempt in range(3):
        ports = [probe.local_source_port(host, attempt) for host in hosts]
        assert len(set(ports)) == len(hosts)
        assert all(1024 < port < 65536 for port in ports)
    everything = {probe.local_source_port(h, a) for h in hosts for a in range(3)}
    assert len(everything) == 3 * len(hosts), "a retry lands on another appliance's port"


def test_an_appliance_beside_the_homey_keeps_the_port_it_had():
    assert probe.local_source_port("192.168.1.90") == 49790
    assert probe.local_source_port("192.168.1.90", 1) == 50090


def test_a_homey_that_cannot_tell_its_subnet_changes_nothing(monkeypatch):
    monkeypatch.setattr(discovery, "local_subnet", lambda *_: ("192.168.1", ""))
    assert probe.local_source_port("10.0.0.90") == 49790


def test_a_lost_appliance_is_looked_for_where_it_was(monkeypatch):
    swept = []

    async def sweep(subnet=None, **_):
        swept.append(subnet)
        return {None: [("192.168.1.5", 49154)],
                "192.168.2": [("192.168.2.41", 49154)]}[subnet]

    monkeypatch.setattr(discovery, "sweep", sweep)
    found = asyncio.run(discovery.sweep_for("192.168.2.40"))
    assert found == [("192.168.2.41", 49154), ("192.168.1.5", 49154)]
    swept.clear()
    assert asyncio.run(discovery.sweep_for("192.168.1.40")) == [("192.168.1.5", 49154)]
    assert swept == [None], "the same subnet twice"


def test_relocation_and_repair_both_look_there():
    for path, name in (("lib/appliance/device.py", "_relocate"),
                       ("lib/appliance/driver.py", "_on_repair_find")):
        source = (ROOT / path).read_text()
        body = source[source.index(f"async def {name}("):]
        body = body[:body.index("\n    async def ", 10)]
        assert "discovery.sweep_for(" in body, name
