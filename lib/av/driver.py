"""Pairing a soundbar or TV, and its Flow cards.

Pairing, Repair and the owner key are the appliance driver's. These devices take nothing
but the owner key, so the view opens on that and offers neither the certificate nor the
search, which needs it.
"""

import functools
import threading

from lib import i18n
from lib.appliance.driver import ApplianceDriver
from lib.av import search


class AvDriver(ApplianceDriver):
    # What the capabilities of this type start with.
    PREFIX = ""
    # The ones whose values differ per device, so that a card has to ask the device.
    CHOICES: tuple[str, ...] = ()

    async def on_init(self) -> None:
        self._stop_search = threading.Event()
        await super().on_init()
        for capability in self.CHOICES:
            stem = capability[len("localthings_"):]
            for getter, card_id in (
                (self.homey.flow.get_condition_card, f"{stem}_is"),
                (self.homey.flow.get_action_card, f"set_{stem}"),
            ):
                self._offer(getter, card_id, self._choices_of(capability))

    async def on_uninit(self) -> None:
        self._stop_search.set()

    def _offer(self, getter, card_id: str, listener, argument: str = "value") -> None:
        try:
            getter(card_id).register_argument_autocomplete_listener(argument, listener)
        except Exception as exc:
            self.log(f"offering the values of {card_id} failed: {exc}")

    @staticmethod
    def _choices_of(capability: str):
        async def listener(query="", device=None, **_):
            wanted = str(query or "").strip().casefold()
            return [{"name": name, "data": value}
                    for value, name in (device.choices(capability) if device else ())
                    if wanted in name.casefold()]

        return listener

    # --- Flow cards -----------------------------------------------------------

    def _flow_cards(self):
        """The cards for this type's own capabilities. The appliance driver has the
        others, and Homey makes the ones for volume, power and playback."""
        for capability in self._custom_capabilities():
            stem = capability[len("localthings_"):]
            yield ("condition", f"{stem}_is", self._chosen(self._condition_for(capability)))
            if self._declared()[capability].get("setable"):
                yield ("action", f"set_{stem}", self._chosen(self._action_for(capability)))

    def _declared(self) -> dict:
        return (self.homey.manifest or {}).get("capabilities") or {}

    def _custom_capabilities(self) -> list:
        return [c for c in self._declared() if c.startswith(self.PREFIX)]

    @staticmethod
    def _chosen(listener):
        """`listener`, given the value itself where a card hands over a picked row."""
        async def run(card_arguments, **_):
            args = dict(card_arguments or {})
            if isinstance(picked := args.get("value"), dict):
                args["value"] = picked.get("data", picked.get("name"))
            return await listener(args)

        return run

    # --- pairing --------------------------------------------------------------

    async def _on_get_state(self, data=None, **_) -> dict:
        return {**await super()._on_get_state(data), "owner_key_only": True}

    async def _probe(self, host: str, *credentials, report=None, **extra) -> dict:
        attempt = functools.partial(
            super()._probe, host, *credentials, report=report, **extra)
        if report is None:      # one of many addresses, which nobody entered
            return await attempt()
        return await search.and_again(attempt, host, report, self._stop_search)

    async def _on_probe(self, job, data=None, **_) -> dict:
        raise ValueError(i18n.translate(
            "error.av_owner_key_only", await self._language(data)))
