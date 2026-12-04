"""Уведомления в аккаунте и необязательная отправка на почту."""

from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from arc.config import Settings
from arc.models import Notification, User, utcnow

logger = logging.getLogger("arc.notifications")


def notify(
    db: Session,
    *,
    user_id: str,
    title: str,
    body: str = "",
    link: str = "",
    kind: str = "info",
    email: str | None = None,
    email_settings: Settings | None = None,
) -> Notification:
    notification = Notification(
        user_id=user_id,
        kind=kind,
        title=title[:160],
        body=body[:600],
        link=link[:300],
    )
    db.add(notification)
    db.flush()
    if email and email_settings and email_settings.smtp_configured:
        send_email(email_settings, email, title, f"{body}\n\n{link}".strip())
    return notification


def unread_count(db: Session, user_id: str) -> int:
    return int(
        db.execute(
            select(func.count())
            .select_from(Notification)
            .where(Notification.user_id == user_id, Notification.read_at.is_(None))
        ).scalar_one()
    )


def mark_read(db: Session, user_id: str, notification_id: str | None = None) -> None:
    stmt = update(Notification).where(Notification.user_id == user_id, Notification.read_at.is_(None))
    if notification_id:
        stmt = stmt.where(Notification.id == notification_id)
    db.execute(stmt.values(read_at=utcnow()))
    db.flush()


def list_for_user(db: Session, user_id: str, limit: int = 100) -> list[Notification]:
    return list(
        db.execute(
            select(Notification)
            .where(Notification.user_id == user_id)
            .order_by(Notification.created_at.desc())
            .limit(limit)
        ).scalars()
    )


def send_email(settings: Settings, to: str, subject: str, body: str) -> bool:
    """Отправляет письмо через настроенный SMTP. Ошибки не прерывают операцию."""
    if not settings.smtp_configured:
        return False
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings.smtp_from
    message["To"] = to
    message.set_content(body)
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
            if settings.smtp_starttls:
                smtp.starttls()
            if settings.smtp_username:
                smtp.login(settings.smtp_username, settings.smtp_password)
            smtp.send_message(message)
        return True
    except (OSError, smtplib.SMTPException) as exc:
        logger.warning("Не удалось отправить письмо: %s", exc)
        return False


def user_email(db: Session, user_id: str) -> str | None:
    user = db.get(User, user_id)
    return user.email if user else None
