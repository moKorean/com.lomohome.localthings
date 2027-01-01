"""A paired soundbar or TV.

An appliance in most ways: the same session, polling, Repair and owner key. What differs
follows the reference, which has measured these boards:

- They are never subscribed to. A subscription cuts the SmartThings app off from the
  device until it is unplugged.
- There is no serial number. The OCF device id in `/oic/d` takes its place.
- Settings come and go with the input, the sound mode and standby. A capability stays
  once it was added, or every evening would take the Flows that use it along.
"""

import time

from lib import i18n
from lib.appliance.device import ApplianceDevice
from lib.per_href import READ_PER_HREF
from lib.registry.av import NOTHING
from lib.resources import OIC_D, OIC_P
from lib.session import Session

# How long a write may take to show (reference `write_settle_s`).
SETTLE_S = 6.0


class AvDevice(ApplianceDevice):
    _NOT_KEPT = "error.av_not_kept"

    def _make_session(self, cert_pem, key_pem) -> Session:
        # `/device/0` has neither of the two, and none of these boards serves it.
        return Session(self._host, self._port, cert_pem, key_pem, log=self.log,
                       owner_key=self._owner_key, read_mode=READ_PER_HREF,
                       ephemeral_port=self._ephemeral_port, also=(OIC_D, OIC_P))

    async def _try_observe(self) -> None:
        """Never. See above."""

    def _undecided(self) -> set:
        return {spec.capability for spec in self._registry.specs}

    def _observable_hrefs(self) -> list:
        """What every round reads, which here is all this list is for."""
        own = set(self.get_capabilities())
        return sorted({
            href for spec in self._registry.specs if spec.capability in own
            for href in (spec.href, *spec.also_moves) if href in self._resources})

    async def _apply_href(self, href: str) -> None:
        # Several readings here depend on more than their own resource.
        if self._registry is None:
            return
        try:
            await self._sync_capability_options()
            await self._apply(self._resources)
        except Exception as exc:
            self.log(f"applying {href} failed: {exc}")

    async def set_capability_value(self, capability: str, value) -> None:
        """A value the picker does not have must not cost the whole poll."""
        try:
            await super().set_capability_value(capability, value)
        except Exception as exc:
            spec = self._registry.spec_for(capability) if self._registry else None
            if spec is None or spec.options is None:
                raise
            self.log(f"Homey did not take {capability}={value!r}: {exc}")

    # --- choices ------------------------------------------------------------

    def choices(self, capability: str) -> list:
        """(id, name) of what can be chosen now, for a Flow card to offer."""
        if self._registry is None:
            return []
        spec = self._registry.spec_for(capability, self._resources)
        if spec is None or spec.options is None:
            return []
        rep = self._resources.get(spec.href) or {}
        found = []
        for row in spec.options(rep, self._resources).get("values", ()):
            try:
                spec.write(row["id"], rep)
            except Exception:
                continue    # held by the device without being on offer
            title = row["title"]
            found.append((row["id"], title.get(self._language) or title["en"]))
        return found

    def _label_value(self, capability: str, value) -> str:
        return dict(self.choices(capability)).get(
            value, "-" if value == NOTHING else super()._label_value(capability, value))

    def _label(self, capability: str) -> str:
        try:
            title = self.homey.manifest["capabilities"][capability]["title"]
            return title.get(self._language) or title["en"]
        except Exception:
            return super()._label(capability)

    # --- writes ---------------------------------------------------------------

    async def _write(self, capability: str, value) -> None:
        spec = (self._registry.spec_for(capability, self._resources)
                if self._registry else None)
        if spec is not None and spec.writable and not spec.applies(self._resources):
            raise RuntimeError(i18n.translate(
                "error.av_not_now", self._language, capability=self._label(capability)))
        if spec is not None and spec.relative:
            await self._command(spec, value)
            return
        await super()._write(capability, value)
        if spec is not None and not spec.confirm:
            # Show what the device made of it, rather than what was asked.
            self._read_back(spec)

    async def _command(self, spec, value) -> None:
        path_segs, body = spec.write(value, self._resources.get(spec.href) or {})
        self.log(f"{spec.capability} -> /{'/'.join(path_segs)} {body}")
        response = await self._session.write(path_segs, body, resend=False)
        if not Session.write_accepted(response):
            raise RuntimeError(i18n.translate(
                "error.write_rejected", self._language,
                capability=self._label(spec.capability), value=value))
        self._read_back(spec)

    def _read_back(self, spec) -> None:
        for href in (spec.href, *spec.also_moves):
            if href in self._resources:
                self._reread_later(href, time.monotonic() + SETTLE_S)
