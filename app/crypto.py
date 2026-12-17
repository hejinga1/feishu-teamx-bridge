"""Small authenticated-encryption helper for secrets at rest."""
from __future__ import annotations

import base64
import binascii
import hashlib

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import Settings


class SecretBox:
    def __init__(self, settings: Settings):
        key = settings.encryption_key_bytes
        # AESGCM requires exactly 32 bytes; the config validator enforces it.
        self._cipher = AESGCM(key)
        self._aad = b"feishu-teamx-bridge:v1"

    def encrypt(self, plaintext: str) -> str:
        nonce = __import__("secrets").token_bytes(12)
        sealed = self._cipher.encrypt(nonce, plaintext.encode("utf-8"), self._aad)
        return base64.urlsafe_b64encode(nonce + sealed).decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        raw = base64.urlsafe_b64decode(ciphertext.encode("ascii"))
        nonce, sealed = raw[:12], raw[12:]
        return self._cipher.decrypt(nonce, sealed, self._aad).decode("utf-8")

    def try_decrypt_legacy(self, ciphertext: str) -> str | None:
        """Read pre-v0.1 plaintext callback secrets, returning None when encrypted."""
        try:
            return self.decrypt(ciphertext)
        except (InvalidTag, ValueError, TypeError, binascii.Error, UnicodeDecodeError):
            return None


def fingerprint(value: str) -> str:
    """Non-reversible metadata useful for support without exposing a secret."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
