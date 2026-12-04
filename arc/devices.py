"""Регистрация устройств: добровольная, по одноразовому коду, с возможностью отзыва."""

from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from arc.audit import record as audit_record
from arc.constants import CONSENT_VERSION
from arc.models import Device, RegistrationCode, User, utcnow
from arc.security import generate_registration_code, generate_token, hash_token, normalize_registration_code

REGISTRATION_CODE_TTL = timedelta(minutes=15)
DEVICE_UID_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


class DeviceError(ValueError):
    pass


def device_state(device: Device, threshold_seconds: int, now=None) -> str:  # type: ignore[no-untyped-def]
    """Статус по времени последнего heartbeat. «Онлайн» не означает присутствие человека."""
    if device.revoked_at is not None:
        return "revoked"
    if device.last_seen_at is None:
        return "never"
    now = now or utcnow()
    delta = (now - device.last_seen_at).total_seconds()
    return "online" if delta <= threshold_seconds else "offline"


def state_label(state: str) -> str:
    return {
        "online": "Подключено",
        "offline": "Не подключено",
        "never": "Ещё не подключалось",
        "revoked": "Регистрация отозвана",
    }.get(state, state)


def create_registration_code(db: Session, user: User, created_by: User | None = None) -> str:
    """Создаёт одноразовый код регистрации. Возвращает код в открытом виде (показывается один раз)."""
    code = generate_registration_code()
    normalized = normalize_registration_code(code)
    db.add(
        RegistrationCode(
            code_hash=hash_token(normalized),
            user_id=user.id,
            expires_at=utcnow() + REGISTRATION_CODE_TTL,
            created_by=created_by.id if created_by else None,
        )
    )
    db.flush()
    return code


def find_valid_code(db: Session, code: str) -> RegistrationCode | None:
    normalized = normalize_registration_code(code or "")
    if not normalized:
        return None
    row = db.execute(
        select(RegistrationCode).where(RegistrationCode.code_hash == hash_token(normalized))
    ).scalar_one_or_none()
    if row is None or row.used_at is not None or row.expires_at <= utcnow():
        return None
    return row


def register_device(
    db: Session,
    *,
    code: str,
    device_uid: str,
    name: str,
    client_version: str,
    consent: bool,
    consent_version: str,
    ip: str | None = None,
    user_agent: str | None = None,
) -> tuple[Device, str]:
    """Регистрирует устройство по одноразовому коду. Возвращает (устройство, токен)."""
    if consent is not True:
        raise DeviceError("Регистрация возможна только после явного согласия с политикой конфиденциальности")
    if consent_version != CONSENT_VERSION:
        raise DeviceError("Версия согласия устарела. Обновите клиент ARC и политику конфиденциальности.")
    device_uid = (device_uid or "").strip()
    if not DEVICE_UID_RE.match(device_uid):
        raise DeviceError("Некорректный идентификатор устройства")

    row = find_valid_code(db, code)
    if row is None:
        raise DeviceError("Код регистрации недействителен или истёк")

    existing = db.execute(
        select(Device).where(Device.device_uid == device_uid, Device.user_id == row.user_id)
    ).scalar_one_or_none()
    if existing is not None and existing.revoked_at is None:
        raise DeviceError("Это устройство уже зарегистрировано. Отзовите регистрацию в аккаунте и повторите.")
    token = generate_token(32)
    if existing is not None:
        # Повторная регистрация после отзыва: используем ту же запись.
        device = existing
        device.token_hash = hash_token(token)
        device.revoked_at = None
        device.revoked_by = None
    else:
        # Гостевая регистрация того же устройства превращается в привязанную:
        # привязка к аккаунту — необязательный шаг, а не новая регистрация.
        device = db.execute(
            select(Device).where(Device.device_uid == device_uid, Device.user_id.is_(None))
        ).scalar_one_or_none()
        if device is None:
            device = Device(
                user_id=row.user_id,
                device_uid=device_uid,
                token_hash=hash_token(token),
                platform="windows",
            )
            db.add(device)
        else:
            device.user_id = row.user_id
            device.token_hash = hash_token(token)
            device.revoked_at = None
            device.revoked_by = None
    device.is_guest = False
    device.name = (name or "").strip()[:100]
    device.client_version = (client_version or "").strip()[:40]
    device.consent_version = CONSENT_VERSION
    device.heartbeat_enabled = True
    device.registered_at = utcnow()
    device.last_seen_at = utcnow()
    db.flush()

    row.used_at = utcnow()
    row.used_by_device_id = device.id
    audit_record(
        db,
        action="device.registered",
        actor_email=None,
        entity_type="device",
        entity_id=device.id,
        details={
            "user_id": row.user_id,
            "client_version": device.client_version,
            "name_sent": bool(device.name),
            "consent_version": CONSENT_VERSION,
        },
        ip=ip,
        user_agent=user_agent,
    )
    return device, token


def register_guest_device(
    db: Session,
    *,
    device_uid: str,
    name: str = "",
    client_version: str = "",
    ip: str | None = None,
    user_agent: str | None = None,
) -> tuple[Device, str]:
    """Гостевая регистрация без кода: клиент готов к работе сразу после запуска.

    Имя компьютера не сохраняется, если пользователь не задал его сам.
    Повторный запуск того же устройства переиспользует запись и выдаёт новый токен.
    """
    device_uid = (device_uid or "").strip()
    if not DEVICE_UID_RE.match(device_uid):
        raise DeviceError("Некорректный идентификатор устройства")
    device = db.execute(
        select(Device).where(Device.device_uid == device_uid, Device.user_id.is_(None))
    ).scalar_one_or_none()
    token = generate_token(32)
    if device is None:
        device = Device(
            user_id=None,
            is_guest=True,
            device_uid=device_uid,
            token_hash=hash_token(token),
            platform="windows",
        )
        db.add(device)
    else:
        device.token_hash = hash_token(token)
        device.revoked_at = None
        device.revoked_by = None
    device.is_guest = True
    device.name = (name or "").strip()[:100]
    device.client_version = (client_version or "").strip()[:40]
    device.consent_version = CONSENT_VERSION
    device.heartbeat_enabled = True
    device.registered_at = utcnow()
    device.last_seen_at = utcnow()
    db.flush()
    audit_record(
        db,
        action="device.guest_registered",
        actor_email=None,
        entity_type="device",
        entity_id=device.id,
        details={"client_version": device.client_version, "name_sent": bool(device.name)},
        ip=ip,
        user_agent=user_agent,
    )
    return device, token


def authenticate(db: Session, token: str) -> Device | None:
    if not token or len(token) > 256:
        return None
    device = db.execute(select(Device).where(Device.token_hash == hash_token(token))).scalar_one_or_none()
    if device is None or device.revoked_at is not None:
        return None
    return device


def touch(db: Session, device: Device, client_version: str | None = None) -> bool:
    """Обновляет время активности. Возвращает False, если heartbeat отключён пользователем."""
    if not device.heartbeat_enabled:
        return False
    device.last_seen_at = utcnow()
    if client_version:
        device.client_version = client_version.strip()[:40]
    db.flush()
    return True


def revoke(db: Session, device: Device, actor: User | None, ip: str | None = None) -> None:
    device.revoked_at = utcnow()
    device.revoked_by = actor.id if actor else None
    device.token_hash = hash_token(generate_token(32))  # старый токен больше не действует
    db.flush()
    audit_record(
        db,
        action="device.revoked",
        actor=actor,
        entity_type="device",
        entity_id=device.id,
        details={"user_id": device.user_id, "by": "admin" if actor else "owner"},
        ip=ip,
    )


def set_heartbeat(db: Session, device: Device, enabled: bool) -> None:
    device.heartbeat_enabled = enabled
    if not enabled:
        device.last_seen_at = None
    db.flush()


def user_devices(db: Session, user_id: str) -> list[Device]:
    return list(
        db.execute(
            select(Device).where(Device.user_id == user_id).order_by(Device.registered_at.desc())
        ).scalars()
    )


__all__ = [
    "DeviceError",
    "REGISTRATION_CODE_TTL",
    "authenticate",
    "create_registration_code",
    "device_state",
    "register_device",
    "register_guest_device",
    "revoke",
    "set_heartbeat",
    "state_label",
    "touch",
    "user_devices",
]
