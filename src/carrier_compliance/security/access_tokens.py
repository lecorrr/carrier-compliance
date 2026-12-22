from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import UUID

import jwt

from carrier_compliance.core.access import ROLE_PERMISSIONS, ActorKind, Principal, Role
from carrier_compliance.core.errors import AuthenticationError, ConfigError

LIFETIME = timedelta(minutes=15)

_ALGORITHM = "HS256"
_ISSUER = "carrier-compliance"
_AUDIENCE = "carrier-compliance-api"
_MIN_KEY_LENGTH = 32


class AccessTokens:
    """Short-lived and checked without the database. A deactivated user or a changed role
    therefore takes effect when the token runs out, at most fifteen minutes later."""

    def __init__(self, key: str, clock: Callable[[], datetime]) -> None:
        if len(key) < _MIN_KEY_LENGTH:
            raise ConfigError(f"the JWT key must have at least {_MIN_KEY_LENGTH} characters")
        self._key = key
        self._clock = clock

    def issue(self, *, user_id: UUID, broker_id: UUID, role: Role) -> str:
        now = self._clock()
        return jwt.encode(
            {
                "iss": _ISSUER,
                "aud": _AUDIENCE,
                "sub": str(user_id),
                "broker": str(broker_id),
                "role": role.value,
                "iat": now,
                "exp": now + LIFETIME,
            },
            self._key,
            algorithm=_ALGORITHM,
        )

    def verify(self, token: str) -> Principal:
        try:
            claims = jwt.decode(
                token,
                self._key,
                algorithms=[_ALGORITHM],
                issuer=_ISSUER,
                audience=_AUDIENCE,
                options={
                    "require": ["exp", "iat", "sub", "broker", "role"],
                    # Compared below, against the same clock that issued it.
                    "verify_exp": False,
                    "verify_iat": False,
                },
            )
            expires_at = float(claims["exp"])
            principal = Principal(
                kind=ActorKind.USER,
                id=UUID(claims["sub"]),
                broker_id=UUID(claims["broker"]),
                permissions=ROLE_PERMISSIONS[Role(claims["role"])],
            )
        except (jwt.InvalidTokenError, ValueError, TypeError) as error:
            raise AuthenticationError("the access token is not valid") from error
        if expires_at <= self._clock().timestamp():
            raise AuthenticationError("the access token has expired")
        return principal
