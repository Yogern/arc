"""Криптографические примитивы: пароли (Argon2id), токены, TOTP, шифрование секретов."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import secrets
import time
from urllib.parse import quote

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from argon2.low_level import Type

from arc.config import Settings

# Argon2id: 64 МиБ памяти, 3 прохода, 4 потока.
_hasher = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256

# Небольшой список очевидно слабых паролей (не заменяет проверку по спискам утечек).
_WEAK_PASSWORDS = frozenset(
    {
        "password",
        "password1",
        "password123",
        "qwertyuiop12",
        "123456789012",
        "administrator",
        "letmein12345",
        "changeme1234",
        "welcome12345",
        "qwerty123456",
        "111111111111",
        "arcadmin1234",
    }
)


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def dummy_verify(password: str = "dummy-password-for-timing") -> None:
    """Проверка фиктивного хеша: выравнивает время ответа для несуществующих аккаунтов."""
    with contextlib.suppress(VerifyMismatchError, VerificationError, InvalidHashError):
        _hasher.verify(DUMMY_HASH, password)


def validate_password_strength(password: str, email: str | None = None) -> list[str]:
    """Возвращает список проблем (пустой список — пароль допустим)."""
    problems: list[str] = []
    if len(password) < MIN_PASSWORD_LENGTH:
        problems.append(f"Минимальная длина пароля — {MIN_PASSWORD_LENGTH} символов.")
    if len(password) > MAX_PASSWORD_LENGTH:
        problems.append(f"Максимальная длина пароля — {MAX_PASSWORD_LENGTH} символов.")
    lowered = password.lower()
    if lowered in _WEAK_PASSWORDS:
        problems.append("Этот пароль слишком распространён.")
    if len(set(password)) < 5:
        problems.append("Пароль состоит из слишком малого числа разных символов.")
    if email:
        local = email.split("@", 1)[0].lower()
        if len(local) >= 3 and local in lowered:
            problems.append("Пароль не должен содержать часть адреса электронной почты.")
    return problems


def generate_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def constant_time_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def generate_registration_code() -> str:
    """Одноразовый код регистрации устройства: 12 символов base32 без похожих символов."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    raw = "".join(secrets.choice(alphabet) for _ in range(12))
    return f"{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"


def normalize_registration_code(code: str) -> str:
    cleaned = "".join(ch for ch in code.upper() if ch.isalnum())
    if len(cleaned) != 12:
        return ""
    return f"{cleaned[0:4]}-{cleaned[4:8]}-{cleaned[8:12]}"


def generate_recovery_codes(count: int = 8) -> list[str]:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    codes = []
    for _ in range(count):
        raw = "".join(secrets.choice(alphabet) for _ in range(10))
        codes.append(f"{raw[0:5]}-{raw[5:10]}")
    return codes


def hash_recovery_code(code: str, settings: Settings) -> str:
    """HMAC с секретом приложения: коды короткие, но высокоэнтропийные."""
    normalized = "".join(ch for ch in code.upper() if ch.isalnum())
    return hmac.new(
        settings.secret_key.encode("utf-8"), normalized.encode("utf-8"), hashlib.sha256
    ).hexdigest()


# --- TOTP (RFC 6238) ---


def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _decode_secret(secret: str) -> bytes:
    padded = secret.upper().replace(" ", "")
    padded += "=" * (-len(padded) % 8)
    return base64.b32decode(padded, casefold=True)


def totp_code(secret: str, at: float | None = None, period: int = 30, digits: int = 6) -> str:
    counter = int((time.time() if at is None else at) // period)
    digest = hmac.new(_decode_secret(secret), counter.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return str(value % (10**digits)).zfill(digits)


def verify_totp(secret: str, code: str, at: float | None = None, period: int = 30, window: int = 1) -> bool:
    cleaned = "".join(ch for ch in code if ch.isdigit())
    if len(cleaned) != 6:
        return False
    now = time.time() if at is None else at
    for drift in range(-window, window + 1):
        candidate = totp_code(secret, now + drift * period, period=period)
        if hmac.compare_digest(candidate, cleaned):
            return True
    return False


def otpauth_uri(secret: str, email: str, issuer: str = "ARC") -> str:
    label = quote(f"{issuer}:{email}", safe="")
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}" "&algorithm=SHA1&digits=6&period=30"
    )


# --- Шифрование секретов в БД ---


def encrypt_secret(settings: Settings, plaintext: str) -> str:
    return settings.fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(settings: Settings, token: str | None) -> str | None:
    if not token:
        return None
    try:
        return settings.fernet.decrypt(token.encode("ascii")).decode("utf-8")
    except Exception:  # noqa: BLE001
        return None


DUMMY_HASH = _hasher.hash("dummy-password-for-timing")
