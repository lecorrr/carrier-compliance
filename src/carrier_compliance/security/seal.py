"""Encrypts webhook signing secrets at rest (AES-256-GCM). The endpoint's id is bound to the
ciphertext, so a sealed secret copied to another row does not open."""

import base64
import binascii
import os
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from carrier_compliance.core.errors import ConfigError

_NONCE_BYTES = 12
KEY_BYTES = 32


class SecretBox:
    def __init__(self, key: str) -> None:
        try:
            raw = base64.b64decode(key, validate=True)
        except binascii.Error as error:
            raise ConfigError("the sealing key is not base64") from error
        if len(raw) != KEY_BYTES:
            raise ConfigError(f"the sealing key must be {KEY_BYTES} bytes, base64")
        self._cipher = AESGCM(raw)

    def seal(self, secret: str, owner: UUID) -> bytes:
        nonce = os.urandom(_NONCE_BYTES)
        return nonce + self._cipher.encrypt(nonce, secret.encode(), owner.bytes)

    def open(self, sealed: bytes, owner: UUID) -> str:
        nonce, ciphertext = sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:]
        try:
            return self._cipher.decrypt(nonce, ciphertext, owner.bytes).decode()
        except InvalidTag as error:
            raise ConfigError("a webhook secret does not open with this sealing key") from error
