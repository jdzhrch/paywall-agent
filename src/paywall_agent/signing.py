"""Content-addressed, Ed25519-signed packages."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .files import write_private

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_ED25519_MULTICODEC = b"\xed\x01"


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def content_id(package: dict[str, Any]) -> str:
    return "df://sha256-" + hashlib.sha256(canonical(package)).hexdigest()


def caller_text(text: str) -> str:
    return text.strip().encode("utf-8", "replace").decode("utf-8")


def request_hash(turns: list[dict[str, str]]) -> str:
    return hashlib.sha256(canonical(turns)).hexdigest()


def _b58encode(data: bytes) -> str:
    number = int.from_bytes(data, "big")
    out = ""
    while number:
        number, rem = divmod(number, 58)
        out = _B58[rem] + out
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + out


def _b58decode(text: str) -> bytes:
    number = 0
    for char in text:
        number = number * 58 + _B58.index(char)
    body = number.to_bytes((number.bit_length() + 7) // 8, "big")
    return b"\0" * (len(text) - len(text.lstrip("1"))) + body


def did_key(public: Ed25519PublicKey) -> str:
    raw = public.public_bytes(Encoding.Raw, PublicFormat.Raw)
    return "did:key:z" + _b58encode(_ED25519_MULTICODEC + raw)


def public_from_did(did: str) -> Ed25519PublicKey:
    if not isinstance(did, str) or len(did) > 64 or not did.startswith("did:key:z"):
        raise ValueError("not a did:key")
    decoded = _b58decode(did.removeprefix("did:key:z"))
    if not decoded.startswith(_ED25519_MULTICODEC) or len(decoded) != 34:
        raise ValueError("not an Ed25519 did:key")
    return Ed25519PublicKey.from_public_bytes(decoded[2:])


class Signer:
    def __init__(self, private: Ed25519PrivateKey) -> None:
        self._private = private
        self.did = did_key(private.public_key())

    @classmethod
    def from_b64(cls, value: str) -> "Signer":
        seed = base64.b64decode(value.strip(), validate=True)
        if len(seed) != 32:
            raise ValueError("signing key must be a 32-byte Ed25519 seed")
        return cls(Ed25519PrivateKey.from_private_bytes(seed))

    def envelope(self, package: dict[str, Any]) -> dict[str, Any]:
        signature = self._private.sign(canonical(package))
        return {
            "package_id": content_id(package),
            "package": package,
            "signature": {
                "alg": "Ed25519",
                "key": self.did,
                "value": base64.urlsafe_b64encode(signature).decode().rstrip("="),
            },
        }


def check_envelope(envelope: dict[str, Any], expected_key: str) -> tuple[bool, bool]:
    """(id matches content, signature valid under expected_key)."""
    package = envelope.get("package")
    id_ok = isinstance(package, dict) and content_id(package) == envelope.get("package_id")
    signature = envelope.get("signature") or {}
    if not isinstance(signature, dict) or signature.get("alg") != "Ed25519" or signature.get("key") != expected_key:
        return id_ok, False
    value = str(signature.get("value", ""))
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        public_from_did(expected_key).verify(raw, canonical(package))
    except (InvalidSignature, ValueError):
        return id_ok, False
    return id_ok, True


def load_signer(data_dir: Path, *, create: bool = False) -> Signer:
    override = os.environ.get("PAYWALL_AGENT_SIGNING_KEY")
    if override is not None:
        try:
            return Signer.from_b64(override)
        except ValueError as exc:
            raise ValueError(f"PAYWALL_AGENT_SIGNING_KEY: {exc}") from exc
    path = data_dir / "signing-key"
    if create and not path.exists():
        seed = Ed25519PrivateKey.generate().private_bytes_raw()
        try:
            write_private(path, base64.b64encode(seed).decode("ascii") + "\n", replace=False)
        except FileExistsError:
            pass
    try:
        return Signer.from_b64(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError("Signing key is missing. Run paywall-agent init first.") from None
    except ValueError as exc:
        raise ValueError(f"signing-key: {exc}") from exc
