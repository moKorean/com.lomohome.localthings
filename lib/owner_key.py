"""An appliance's owner key, for the models that take no certificate.

Family Hub refrigerators, LCD ovens, Bespoke AI washer-dryers, televisions and
soundbars refuse every client certificate and answer only to the pre-shared key that
was provisioned when the appliance was registered (reference #435). On the wire it is a
different DTLS handshake and nothing else: past it, the same resources are served.

The user brings the key. The app says nothing about how to obtain one.

The key is a credential for one appliance, so nothing here formats it into a message:
an invalid one raises a fixed sentence, and the object prints as its class name.
"""

import re
from uuid import UUID

from .const import FRAGMENT_LENGTH, STORE_OWNER_IDENTITY, STORE_OWNER_KEY

_KEY = re.compile(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{64}")

_BAD_IDENTITY = "error.owner_identity_invalid"
_BAD_KEY = "error.owner_key_invalid"


class InvalidOwnerKey(ValueError):
    """The identity or key is not usable. Never carries the value it refused.

    `error_key` names the sentence to show, as `ProbeFailure` does.
    """

    def __init__(self, error_key: str):
        self.error_key = error_key
        super().__init__(error_key)


class OwnerKey:
    """A validated identity and key pair."""

    __slots__ = ("_identity", "_key")

    def __init__(self, identity: str, key: str):
        try:
            parsed = UUID(str(identity).strip())
        except ValueError:
            raise InvalidOwnerKey(_BAD_IDENTITY) from None
        if parsed.int == 0:
            # What an appliance nobody has registered reports as its owner.
            raise InvalidOwnerKey(_BAD_IDENTITY)
        text = str(key).strip()
        if _KEY.fullmatch(text) is None:
            raise InvalidOwnerKey(_BAD_KEY)
        self._identity = parsed.bytes
        self._key = bytes.fromhex(text)

    def __repr__(self) -> str:
        return "OwnerKey(<redacted>)"

    def __reduce__(self):
        raise TypeError("an owner key is not serialised implicitly")

    def to_store(self) -> dict:
        """What the device's store keeps. The one place the key leaves this object."""
        return {STORE_OWNER_IDENTITY: str(UUID(bytes=self._identity)),
                STORE_OWNER_KEY: self._key.hex()}

    @classmethod
    def from_store(cls, store: dict) -> "OwnerKey | None":
        """The key a paired appliance was given, or None if it uses the certificate."""
        if not (store or {}).get(STORE_OWNER_KEY):
            return None
        return cls(store.get(STORE_OWNER_IDENTITY), store[STORE_OWNER_KEY])

    def provider(self):
        """The library's authentication provider for this key."""
        from smartthings_local.protocol.auth import PskAuth

        return PskAuth(identity=self._identity, key=self._key)


def fragmenting_provider(cert_pem: str, key_pem: str):
    """The certificate, over the engine that offers `max_fragment_length`."""
    from smartthings_local.protocol.auth import FragmentingCertificateAuth

    return FragmentingCertificateAuth.from_memory(
        cert_pem, key_pem, max_fragment_length=FRAGMENT_LENGTH)


def session_credentials(cert_pem: str, key_pem: str, owner_key: OwnerKey | None,
                        fragmented: bool = False) -> dict:
    """The credential arguments for a `DtlsCoapSession`: one kind or the other."""
    if owner_key is not None:
        return {"auth": owner_key.provider()}
    if fragmented:
        return {"auth": fragmenting_provider(cert_pem, key_pem)}
    return {"cert_pem": cert_pem, "key_pem": key_pem}
