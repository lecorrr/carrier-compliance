from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID


class Permission(StrEnum):
    CARRIERS_READ = "carriers:read"
    CARRIERS_WRITE = "carriers:write"
    CERTIFICATES_UPLOAD = "certificates:upload"
    CERTIFICATES_REVIEW = "certificates:review"
    REQUIREMENTS_WRITE = "requirements:write"
    WEBHOOKS_MANAGE = "webhooks:manage"
    USERS_MANAGE = "users:manage"
    API_KEYS_MANAGE = "api_keys:manage"


class Role(StrEnum):
    ADMIN = "admin"
    COMPLIANCE = "compliance"
    DISPATCHER = "dispatcher"


ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.ADMIN: frozenset(Permission),
    Role.COMPLIANCE: frozenset(
        {
            Permission.CARRIERS_READ,
            Permission.CARRIERS_WRITE,
            Permission.CERTIFICATES_UPLOAD,
            Permission.CERTIFICATES_REVIEW,
            Permission.REQUIREMENTS_WRITE,
        }
    ),
    Role.DISPATCHER: frozenset({Permission.CARRIERS_READ, Permission.CERTIFICATES_UPLOAD}),
}

# What a machine may be given. Deciding on a certificate and managing people stay with people.
API_KEY_PERMISSIONS = frozenset(
    {Permission.CARRIERS_READ, Permission.CARRIERS_WRITE, Permission.CERTIFICATES_UPLOAD}
)


class ActorKind(StrEnum):
    USER = "user"
    API_KEY = "api_key"


@dataclass(frozen=True, slots=True)
class Principal:
    kind: ActorKind
    id: UUID
    broker_id: UUID
    permissions: frozenset[Permission]

    def may(self, permission: Permission) -> bool:
        return permission in self.permissions
