"""Roles and permissions (architecture §9.4).

Routes check **permissions**, never role names. Panels are devices, not users: a paired panel has
``panel.use`` for its own slug, plus ``panel.advanced`` while this browser holds a live elevation —
whether a request holds such a credential is decided by ``auth.panels``/``auth.elevation`` (through
``auth.guards``); :func:`panel_permissions` only says what that credential then allows.

======================  =====  ========  ============  ===========
Permission              admin  operator  Paired panel  Panel + PIN
======================  =====  ========  ============  ===========
``panel.use``           ✓      ✓         ✓             ✓
``panel.advanced``      ✓      ✓         –             ✓ (elevated)
``status.view``         ✓      ✓         –             –
``controls.operate``    ✓      ✓         –             –
``config.edit``         ✓      –         –             –
``users.manage``        ✓      –         –             –
``security.manage``     ✓      –         –             –
======================  =====  ========  ============  ===========
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from typing import Final

__all__ = [
    "ELEVATED_PANEL_PERMISSIONS",
    "PANEL_PERMISSIONS",
    "ROLE_PERMISSIONS",
    "Permission",
    "Role",
    "has_permission",
    "panel_permissions",
    "permissions_for",
]


class Permission(enum.StrEnum):
    PANEL_USE = "panel.use"  # main-section controls of a panel
    PANEL_ADVANCED = "panel.advanced"  # advanced section of a panel
    STATUS_VIEW = "status.view"  # dashboard, health, audit
    CONTROLS_OPERATE = "controls.operate"  # any control from the dashboard or API
    CONFIG_EDIT = "config.edit"  # devices, controls, panels, settings
    USERS_MANAGE = "users.manage"  # users and sessions
    SECURITY_MANAGE = "security.manage"  # PINs, pairing, lockouts


class Role(enum.StrEnum):
    ADMIN = "admin"
    OPERATOR = "operator"


ROLE_PERMISSIONS: Final[Mapping[Role, frozenset[Permission]]] = {
    Role.ADMIN: frozenset(Permission),
    Role.OPERATOR: frozenset(
        {
            Permission.PANEL_USE,
            Permission.PANEL_ADVANCED,
            Permission.STATUS_VIEW,
            Permission.CONTROLS_OPERATE,
        }
    ),
}

PANEL_PERMISSIONS: Final = frozenset({Permission.PANEL_USE})
"""A panel credential (pairing token, allowlisted IP, open mode) — for **its own** panel only."""

ELEVATED_PANEL_PERMISSIONS: Final = frozenset({Permission.PANEL_USE, Permission.PANEL_ADVANCED})
"""A panel credential plus a live elevation bound to this browser (architecture §9.5)."""


def permissions_for(role: str | Role | None) -> frozenset[Permission]:
    """Permissions of a role; unknown roles get none."""
    try:
        return ROLE_PERMISSIONS[Role(role)] if role is not None else frozenset()
    except ValueError:
        return frozenset()


def has_permission(role: str | Role | None, permission: Permission | str) -> bool:
    try:
        return Permission(permission) in permissions_for(role)
    except ValueError:
        return False


def panel_permissions(*, elevated: bool) -> frozenset[Permission]:
    """What a panel credential allows on its own panel (never anything outside it)."""
    return ELEVATED_PANEL_PERMISSIONS if elevated else PANEL_PERMISSIONS
