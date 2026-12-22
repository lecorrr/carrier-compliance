"""Opaque credentials: refresh tokens, API keys and invitations.

Each is `<prefix>_<broker id><record id><secret>`, base64url. The broker id only says where to
look; it proves nothing until the secret matches the hash stored in that broker's row. The
secret has 256 random bits, so a plain SHA-256 is enough to store it.
"""

import base64
import binascii
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

_SECRET_BYTES = 32


class TokenPrefix(StrEnum):
    REFRESH = "ccr"
    API_KEY = "cck"
    INVITATION = "cci"


@dataclass(frozen=True, slots=True)
class OpaqueToken:
    prefix: TokenPrefix
    broker_id: UUID
    record_id: UUID
    secret: bytes

    def reveal(self) -> str:
        body = self.broker_id.bytes + self.record_id.bytes + self.secret
        return f"{self.prefix}_{base64.urlsafe_b64encode(body).decode().rstrip('=')}"

    @property
    def secret_hash(self) -> bytes:
        return hashlib.sha256(self.secret).digest()

    def matches(self, stored_hash: bytes) -> bool:
        return hmac.compare_digest(self.secret_hash, stored_hash)


def issue_token(prefix: TokenPrefix, broker_id: UUID, record_id: UUID) -> OpaqueToken:
    return OpaqueToken(prefix, broker_id, record_id, secrets.token_bytes(_SECRET_BYTES))


def parse_token(prefix: TokenPrefix, text: str) -> OpaqueToken | None:
    start, _, body = text.partition("_")
    if start != prefix:
        return None
    try:
        raw = base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(raw) != 32 + _SECRET_BYTES:
        return None
    return OpaqueToken(prefix, UUID(bytes=raw[:16]), UUID(bytes=raw[16:32]), raw[32:])
