from functools import cache

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError

from carrier_compliance.core.errors import ConflictError

MIN_LENGTH = 15
MAX_LENGTH = 128

# OWASP's minimum for Argon2id: 19 MiB, 2 iterations, 1 lane.
_hasher = PasswordHasher(memory_cost=19 * 1024, time_cost=2, parallelism=1)


@cache
def _decoy_hash() -> str:
    """Checked when the account does not exist, so that both answers take the same time."""
    return _hasher.hash("no account has this password")


def hash_password(password: str, *, email: str) -> str:
    if len(set(password)) < 6 or email.partition("@")[0].casefold() in password.casefold():
        raise ConflictError("choose a password that is harder to guess")
    return _hasher.hash(password)


def verify_password(password: str, stored: str | None) -> bool:
    try:
        return _hasher.verify(stored or _decoy_hash(), password) and stored is not None
    except (Argon2Error, InvalidHashError):
        return False
