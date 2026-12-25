"""In-app notifications, mirrored by email when the user has an address."""

import logging
import uuid

from sqlalchemy.orm import Session

from app.db.models import Notification, User
from app.services.email import send_email

logger = logging.getLogger(__name__)


def notify(
    db: Session,
    *,
    user: User,
    kind: str,
    title: str,
    body: str,
    tenant_id: uuid.UUID | None = None,
) -> Notification:
    notification = Notification(user_id=user.id, tenant_id=tenant_id, kind=kind, title=title, body=body)
    db.add(notification)
    if user.email:
        try:
            send_email(user.email, title, body)
        except Exception:
            # The in-app notification is the record of truth; email is best effort.
            logger.exception("Could not email notification %s to user %s", kind, user.id)
    return notification
