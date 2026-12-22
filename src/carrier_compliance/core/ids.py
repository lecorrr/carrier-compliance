import secrets
import time
from uuid import UUID


def new_id() -> UUID:
    """A version 7 UUID: ordered by creation time, which keeps indexes compact and lets a
    list be paged by id alone. The standard library has this from Python 3.14."""
    milliseconds = time.time_ns() // 1_000_000
    value = (milliseconds & 0xFFFF_FFFF_FFFF) << 80
    value |= 0x7 << 76
    value |= secrets.randbits(12) << 64
    value |= 0b10 << 62
    value |= secrets.randbits(62)
    return UUID(int=value)
