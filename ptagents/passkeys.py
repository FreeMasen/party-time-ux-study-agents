"""A phone's passkeys, simulated: the authenticator side of WebAuthn.

Agents can't run JavaScript or press Face ID, so when one submits a form
the site marks as a passkey form (`data-passkey`), the browser plays the
part the page's script and the phone would: it asks the site for a
challenge, makes or uses a key from this device's keychain, and sends the
result back, just as public/js/passkeys.js does in a real browser.

The keychain belongs to the device, not the browser: clearing cookies or a
private window keeps it (as on a real phone), but a wiped or new phone
starts empty. Keys are ES256 (P-256), "none" attestation, user verified.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
from dataclasses import dataclass, field


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def from_b64url(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _cbor_head(major: int, n: int) -> bytes:
    if n < 24:
        return bytes([major << 5 | n])
    if n < 256:
        return bytes([major << 5 | 24, n])
    if n < 65536:
        return bytes([major << 5 | 25]) + struct.pack(">H", n)
    return bytes([major << 5 | 26]) + struct.pack(">I", n)


def cbor(v) -> bytes:
    """Just enough CBOR for WebAuthn: ints, bytes, text and maps."""
    if isinstance(v, bool) or v is None:
        raise TypeError("not needed")
    if isinstance(v, int):
        return _cbor_head(0, v) if v >= 0 else _cbor_head(1, -1 - v)
    if isinstance(v, bytes):
        return _cbor_head(2, len(v)) + v
    if isinstance(v, str):
        b = v.encode()
        return _cbor_head(3, len(b)) + b
    if isinstance(v, dict):
        return _cbor_head(5, len(v)) + b"".join(cbor(k) + cbor(x) for k, x in v.items())
    raise TypeError(type(v))


class PasskeyError(Exception):
    """What the phone would show instead of saving or using a passkey."""


@dataclass
class Passkey:
    rp_id: str
    credential_id: bytes
    user_handle: bytes
    user_name: str
    key: object  # cryptography's EllipticCurvePrivateKey
    count: int = 0


@dataclass
class Keychain:
    """One device's passkeys."""
    keys: list[Passkey] = field(default_factory=list)

    def clear(self):
        self.keys.clear()

    def for_site(self, rp_id: str) -> list[Passkey]:
        return [k for k in self.keys if k.rp_id == rp_id]

    def create(self, options: dict, origin: str) -> dict:
        """navigator.credentials.create: a new passkey, as the JSON the site's
        script would send to /passkeys/register/finish."""
        from cryptography.hazmat.primitives.asymmetric import ec

        rp_id = options["rp"]["id"]
        if not any(p.get("alg") == -7 for p in options.get("pubKeyCredParams", [])):
            raise PasskeyError("This phone can't make the kind of passkey the site asks for.")
        excluded = {from_b64url(c["id"]) for c in options.get("excludeCredentials", [])}
        if any(k.credential_id in excluded for k in self.for_site(rp_id)):
            raise PasskeyError("This phone already has a passkey for you on this site.")
        user_handle = from_b64url(options["user"]["id"])
        # A device keeps one passkey per site and account; a new one replaces it.
        self.keys = [k for k in self.keys if not (k.rp_id == rp_id and k.user_handle == user_handle)]
        key = ec.generate_private_key(ec.SECP256R1())
        nums = key.public_key().public_numbers()
        cose = cbor({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})
        pk = Passkey(rp_id, os.urandom(16), user_handle, options["user"].get("name", ""), key)
        self.keys.append(pk)
        auth = (hashlib.sha256(rp_id.encode()).digest() + bytes([0x01 | 0x04 | 0x40]) + struct.pack(">I", 0)
                + bytes(16) + struct.pack(">H", len(pk.credential_id)) + pk.credential_id + cose)
        client = json.dumps({"type": "webauthn.create", "challenge": options["challenge"], "origin": origin,
                             "crossOrigin": False}, separators=(",", ":")).encode()
        return {"id": b64url(pk.credential_id), "clientDataJSON": b64url(client),
                "attestationObject": b64url(cbor({"fmt": "none", "attStmt": {}, "authData": auth}))}

    def get(self, options: dict, origin: str) -> dict:
        """navigator.credentials.get: signs the site's challenge with this
        device's passkey for it, as the JSON for /passkeys/login/finish."""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec

        rp_id = options["rpId"]
        allowed = {from_b64url(c["id"]) for c in options.get("allowCredentials", [])}
        keys = [k for k in self.for_site(rp_id) if not allowed or k.credential_id in allowed]
        if not keys:
            raise PasskeyError("Your phone looks for a passkey for this site and doesn't find one.")
        pk = keys[-1]
        pk.count += 1
        auth = hashlib.sha256(rp_id.encode()).digest() + bytes([0x01 | 0x04]) + struct.pack(">I", pk.count)
        client = json.dumps({"type": "webauthn.get", "challenge": options["challenge"], "origin": origin,
                             "crossOrigin": False}, separators=(",", ":")).encode()
        sig = pk.key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64url(pk.credential_id), "clientDataJSON": b64url(client),
                "authenticatorData": b64url(auth), "signature": b64url(sig), "userHandle": b64url(pk.user_handle)}
