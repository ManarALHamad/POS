"""Append-only audit trail helpers (rows are delete-protected by DB triggers)."""

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import PlatformAuditLog, ShopAuditLog


def record_platform_action(
    db: Session,
    *,
    actor_id: uuid.UUID | None,
    action: str,
    target_type: str,
    target_id: uuid.UUID | str | None = None,
    tenant_id: uuid.UUID | None = None,
    reason: str | None = None,
    details: dict[str, Any] | None = None,
    ip_address: str | None = None,
) -> PlatformAuditLog:
    entry = PlatformAuditLog(
        actor_user_id=actor_id,
        action=action,
        target_type=target_type,
        target_id=str(target_id) if target_id is not None else None,
        tenant_id=tenant_id,
        reason=reason,
        details=details,
        ip_address=ip_address,
    )
    db.add(entry)
    return entry


def record_shop_action(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    shop_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | str | None = None,
    details: dict[str, Any] | None = None,
    ip_address: str | None = None,
) -> ShopAuditLog:
    entry = ShopAuditLog(
        tenant_id=tenant_id,
        shop_id=shop_id,
        actor_id=actor_id,
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id) if entity_id is not None else None,
        details=details,
        ip_address=ip_address,
    )
    db.add(entry)
    return entry
