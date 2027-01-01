"""An appliance's owner key, for the models that take no certificate.

Family Hub refrigerators, LCD ovens, Bespoke AI washer-dryers, televisions and
soundbars refuse every client certificate and answer only to the pre-shared key that
was provisioned when the appliance was registered (reference #435). On the wire it is a
different DTLS handshake and nothing else: past it, the same resources are served.

**This is the transport half only.** Nothing in the app asks for a key or stores one.
Where a per-appliance secret is kept, and how far the app should go in telling people
how to obtain one, are the owner's decisions and are laid out in docs/BACKLOG.md.

The key is a credential for one appliance, so nothing here formats it into a message:
an invalid one raises a fixed sentence, and the object prints as its class name.
"""

import re
from uuid import UUID

_KEY = re.compile(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{64}")


class InvalidOwnerKey(ValueError):
    """The identity or key is not usable. Never carries the value it refused."""


class OwnerKey:
    """A validated identity and key pair."""

    __slots__ = ("_identity", "_key")

    def __init__(self, identity: str, key: str):
        try:
            parsed = UUID(str(identity).strip())
        except ValueError:
            raise InvalidOwnerKey("the owner identity is not a UUID") from None
        if parsed.int == 0:
            # What an appliance nobody has registered reports as its owner.
            raise InvalidOwnerKey("the owner identity is not a UUID")
        text = str(key).strip()
        if _KEY.fullmatch(text) is None:
            raise InvalidOwnerKey("the owner key is not 128- or 256-bit hex")
        self._identity = parsed.bytes
        self._key = bytes.fromhex(text)

    def __repr__(self) -> str:
        return "OwnerKey(<redacted>)"

    def __reduce__(self):
        raise TypeError("an owner key is not serialised implicitly")

    def provider(self):
        """The library's authentication provider for this key."""
        from smartthings_local.protocol.auth import PskAuth

        return PskAuth(identity=self._identity, key=self._key)


def session_credentials(cert_pem: str, key_pem: str, owner_key: OwnerKey | None) -> dict:
    """The credential arguments for a `DtlsCoapSession`: one kind or the other."""
    if owner_key is not None:
        return {"auth": owner_key.provider()}
    return {"cert_pem": cert_pem, "key_pem": key_pem}
