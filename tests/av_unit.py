"""A soundbar or TV made of one of the reference's dumps, and a Homey to pair it with.

Nothing of this kind was ever connected to this app, so the dumps are the only evidence.
The unit holds what it is told and can be made to misbehave; what it says it holds is
the dump's own.
"""

import asyncio
import importlib.util
import json
import threading
import types
from pathlib import Path

import cbor2
import pytest
from test_owner_key_entry import Appliance, View, modules, reach  # noqa: F401

from lib import i18n

ROOT = Path(__file__).parent.parent
DUMPS = ROOT.parent / "localthings-reference" / "tests" / "fixtures"
DI = "3f0c1a52-7b1e-4f0a-9a63-0123456789ab"
MODEL = "HW-TEST"


def dump(name: str) -> tuple[dict, tuple]:
    """(resources, device types) of a reference dump."""
    path = DUMPS / f"{name}_device.json"
    if not path.is_file():
        pytest.skip("reference checkout not present")
    data = json.loads(path.read_text())
    return ({row["href"]: row["rep"] for row in data["device0"]},
            tuple(data["identity"]["device_types"]))


def dumps(kind: str) -> list[str]:
    return sorted(p.name[:-len("_device.json")] for p in DUMPS.glob(f"{kind}_*_device.json"))


REFUSED = {"controlResponse": {"result": False}}


class Unit(Appliance):
    """Serves each resource on its own and no `/device/0`, like all of these boards."""

    def __init__(self, resources, types, di=DI, **kwargs):
        super().__init__({**resources,
                          "/oic/d": {"rt": list(types), "di": di, "n": "Living room"},
                          "/oic/p": {"mnmo": MODEL, "pi": "x"}},
                         device0="missing", **kwargs)
        self.posts, self.stubborn, self.refuses, self.deaf = [], set(), {}, False
        self.waits = []             # (port, how long its handshake may take)
        self.subscribed = []        # which nothing here may ever do

    def answer(self, href, query):
        if self.deaf:
            raise TimeoutError("no answer")
        return super().answer(href, query)

    def __call__(self, host, port, **kwargs):
        library = super().__call__(host, port, **kwargs)
        connect = library.connect
        library.connect = lambda timeout=None: (self.waits.append((port, timeout)), connect())

        def post(path, payload, timeout=None, **_):
            href, body = "/" + "/".join(path), cbor2.loads(payload)
            self.posts.append((href, body))
            if self.deaf:
                raise TimeoutError("no answer")
            if href in self.refuses:
                said = self.refuses[href]
                return (said, b"") if isinstance(said, int) else (0x44, cbor2.dumps(said))
            if href not in self.stubborn:
                self.take(href, body)
            return 0x44, b""

        def subscribe(path, **_):
            self.subscribed.append(path)

        library.post, library.subscribe = post, subscribe
        return library

    def take(self, href, body):
        self.resources[href] = {**self.resources.get(href, {}), **body}

    def sent(self, href):
        return [body for path, body in self.posts if path == href]


MANIFEST = {
    "version": "0",
    "capabilities": {p.stem: json.loads(p.read_text())
                     for p in (ROOT / ".homeycompose/capabilities").glob("*.json")},
}


class Card:
    def __init__(self):
        self.run, self.offers = None, {}

    def register_run_listener(self, listener):
        self.run = listener

    def register_argument_autocomplete_listener(self, name, listener):
        self.offers[name] = listener


class Flow:
    """Hands out the cards the app declares, and refuses any other, as Homey does."""

    def __init__(self):
        self.cards = {}

    def _card(self, kind, card_id):
        path = ROOT / f".homeycompose/flow/{kind}/{card_id}.json"
        if not path.is_file():
            raise KeyError(f"no {kind} card {card_id}")
        return self.cards.setdefault((kind, card_id), Card())

    def get_action_card(self, card_id):
        return self._card("actions", card_id)

    def get_condition_card(self, card_id):
        return self._card("conditions", card_id)

    def get_device_trigger_card(self, card_id):
        return self._card("triggers", card_id)


def homey():
    return types.SimpleNamespace(manifest=MANIFEST, flow=Flow())


def load(module: str):
    """A drivers/<id>/ shim. They all have the same two module names."""
    path = ROOT / "drivers" / f"{module}.py"
    spec = importlib.util.spec_from_file_location(module.replace("/", "_"), path)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded.homey_export


class HomeyDevice:
    """The parts of Homey's Device that a paired unit uses."""

    def hold(self, store, capabilities):
        self.homey = homey()
        self.store, self.capabilities = dict(store), list(capabilities)
        self.values, self.options, self.settings = {}, {}, {}
        self.available, self.logged, self.klass = None, [], "other"
        self.listeners = {}
        return self

    def get_store(self):
        return dict(self.store)

    async def set_store_value(self, key, value):
        self.store[key] = value

    def get_name(self):
        return "unit"

    def get_available(self):
        return self.available is True

    async def set_available(self):
        self.available = True

    async def set_unavailable(self, message=None):
        self.available = message or False

    def get_capabilities(self):
        return list(self.capabilities)

    def has_capability(self, capability):
        return capability in self.capabilities

    async def add_capability(self, capability):
        self.capabilities.append(capability)

    async def remove_capability(self, capability):
        self.capabilities.remove(capability)

    def register_capability_listener(self, capability, listener):
        self.listeners[capability] = listener

    async def trigger_capability_listener(self, capability, value, **_):
        await self.listeners[capability](value)

    def get_capability_value(self, capability):
        return self.values.get(capability)

    async def set_capability_value(self, capability, value):
        self.values[capability] = value

    async def set_capability_options(self, capability, options):
        self.options[capability] = options

    def get_class(self):
        return self.klass

    async def set_class(self, value):
        self.klass = value

    def get_settings(self):
        return dict(self.settings)

    async def set_settings(self, values):
        self.settings.update(values)

    def log(self, *args):
        self.logged.append(" ".join(map(str, args)))

    error = log


async def pair(driver_id, language="en", **key):
    """What the driver answers to an address and a key typed into its view."""
    driver = object.__new__(load(f"{driver_id}/driver"))
    driver.homey, driver.logged = homey(), []
    driver.log = lambda *args: driver.logged.append(" ".join(map(str, args)))
    driver.get_devices = lambda: []
    view = View()
    driver._stop_search = threading.Event()
    await driver.on_pair(view)
    return await view.key(**key)


async def started(driver_id, payload=None):
    """A paired unit that has been started and polled once, without its poll loop."""
    if payload is None:
        payload = (await pair(driver_id))["result"]["device"]
    cls = load(f"{driver_id}/device")
    device = type("Paired", (cls, HomeyDevice), {})()
    device.hold(payload["store"], payload["capabilities"])

    async def no_loop():
        await asyncio.Event().wait()

    device._poll_loop = no_loop
    await device.on_init()
    await device._poll_once()
    return device


def text(key, **values):
    return i18n.translate(key, "en", **values)


@pytest.fixture
def av(modules, reach, monkeypatch):  # noqa: F811
    """`reach`, with what lib.av needs in place, no wait before reading back, and no
    network to search."""
    from lib.av import search
    from lib.av.device import AvDevice
    monkeypatch.setattr(search, "moved", lambda host, port, quick=False: [])
    monkeypatch.setattr(search, "refuses", lambda host, port: False)
    monkeypatch.setattr(search, "is_up", lambda host: False)
    monkeypatch.setattr(search, "find", lambda *_: pytest.fail("searched every port"))
    monkeypatch.setitem(AvDevice._confirm_write.__globals__, "CONFIRM_WAIT_S", 0)
    return reach
