"""Проверка цифровых подписей Windows (Authenticode) на чистом Python.

Модуль не зависит от Windows и используется и сервером ARC (при загрузке пакета),
и Windows-клиентом (перед запуском установщика).

Что проверяется для PE (``.exe``/``.dll``):
  * наличие таблицы сертификатов в PE-заголовке;
  * совпадение хеша файла (по алгоритму Authenticode) с подписанным значением;
  * подпись атрибутов закрытым ключом сертификата подписанта.

Что НЕ проверяется: цепочка доверия до корневого сертификата, срок действия и
отзыв сертификата, каталоги подписей Windows. Эту проверку выполняет Windows
при запуске подписанного установщика.
"""

from __future__ import annotations

import hashlib
import struct
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from asn1crypto import algos, cms, core
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

SPC_INDIRECT_DATA_OID = "1.3.6.1.4.1.311.2.1.4"
MSIX_SIGNATURE_ENTRY = "AppxSignature.p7x"

_HASH_ALGOS: dict[str, Any] = {
    "md5": hashes.MD5,
    "sha1": hashes.SHA1,
    "sha256": hashes.SHA256,
    "sha384": hashes.SHA384,
    "sha512": hashes.SHA512,
}

_CHUNK = 1 << 20


@dataclass
class SignatureInfo:
    """Результат анализа подписи файла."""

    format: str = "none"  # pe | msi | msix | none
    present: bool = False
    verified: bool | None = None  # True/False — проверена математически; None — не проверялась
    signer: str = ""
    issuer: str = ""
    thumbprint: str = ""
    digest_algorithm: str = ""
    signed_at: str = ""
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def inspect_file(path: str | Path) -> SignatureInfo:
    """Определяет формат файла и анализирует его цифровую подпись."""
    path = Path(path)
    try:
        with path.open("rb") as fh:
            head = fh.read(8)
    except OSError as exc:
        return SignatureInfo(notes=[f"Не удалось прочитать файл: {exc}"])

    if head[:2] == b"MZ":
        return _inspect_pe(path)
    if head == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return _inspect_msi(path)
    if head[:4] == b"PK\x03\x04":
        return _inspect_msix(path)
    return SignatureInfo(format="none", present=False)


# --- PE / Authenticode ---


@dataclass
class _PeLayout:
    size: int
    checksum_offset: int
    security_dir_offset: int
    cert_offset: int
    cert_size: int


def _read_pe_layout(fh) -> _PeLayout | None:  # type: ignore[no-untyped-def]
    fh.seek(0, 2)
    size = fh.tell()
    fh.seek(0)
    head = fh.read(64)
    if len(head) < 64 or head[:2] != b"MZ":
        return None
    (e_lfanew,) = struct.unpack_from("<I", head, 0x3C)
    if e_lfanew < 0x40 or e_lfanew > size - 24:
        return None
    fh.seek(e_lfanew)
    if fh.read(4) != b"PE\0\0":
        return None
    coff = fh.read(20)
    if len(coff) != 20:
        return None
    _machine, _nsec, _ts, _psym, _nsym, size_opt, _chars = struct.unpack("<HHIIIHH", coff)
    opt_start = e_lfanew + 24
    if size_opt < 96 or opt_start + size_opt > size:
        return None
    opt = fh.read(size_opt)
    (magic,) = struct.unpack_from("<H", opt, 0)
    if magic == 0x10B:
        dd_offset = 96
    elif magic == 0x20B:
        dd_offset = 112
    else:
        return None
    if size_opt < dd_offset + 5 * 8:
        return None
    (num_rva,) = struct.unpack_from("<I", opt, dd_offset - 4)
    if num_rva < 5:
        return None
    cert_offset, cert_size = struct.unpack_from("<II", opt, dd_offset + 4 * 8)
    return _PeLayout(
        size=size,
        checksum_offset=opt_start + 64,
        security_dir_offset=opt_start + dd_offset + 4 * 8,
        cert_offset=cert_offset,
        cert_size=cert_size,
    )


def _authenticode_digest(fh, layout: _PeLayout, algo) -> bytes:  # type: ignore[no-untyped-def]
    """Хеш файла по правилам Authenticode.

    Исключаются: поле контрольной суммы PE, запись каталога сертификатов и сама
    таблица сертификатов. Данные после таблицы сертификатов в хеш включаются.
    """
    digest = hashlib.new(algo.name)

    def feed(start: int, end: int) -> None:
        if end <= start:
            return
        fh.seek(start)
        remaining = end - start
        while remaining > 0:
            chunk = fh.read(min(_CHUNK, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)

    feed(0, layout.checksum_offset)
    feed(layout.checksum_offset + 4, layout.security_dir_offset)
    if layout.cert_size == 0 or layout.cert_offset == 0:
        feed(layout.security_dir_offset + 8, layout.size)
    else:
        feed(layout.security_dir_offset + 8, layout.cert_offset)
        cert_end = layout.cert_offset + layout.cert_size
        if cert_end < layout.size:
            feed(cert_end, layout.size)
    return digest.digest()


def _inspect_pe(path: Path) -> SignatureInfo:
    info = SignatureInfo(format="pe")
    try:
        with path.open("rb") as fh:
            layout = _read_pe_layout(fh)
            if layout is None:
                info.notes.append("Файл не похож на корректный PE.")
                return info
            if layout.cert_size == 0 or layout.cert_offset == 0:
                info.present = False
                info.verified = False
                info.notes.append("Цифровая подпись отсутствует.")
                return info
            if layout.cert_offset + layout.cert_size > layout.size:
                info.present = True
                info.verified = False
                info.notes.append("Таблица сертификатов выходит за пределы файла.")
                return info

            fh.seek(layout.cert_offset)
            header = fh.read(8)
            if len(header) != 8:
                info.present = True
                info.verified = False
                info.notes.append("Не удалось прочитать заголовок сертификата.")
                return info
            dw_length, _revision, cert_type = struct.unpack("<IHH", header)
            if cert_type != 0x0002:
                info.present = True
                info.verified = None
                info.notes.append("Неподдерживаемый тип записи сертификата.")
                return info
            blob_length = min(dw_length, layout.cert_size) - 8
            if blob_length <= 0:
                info.present = True
                info.verified = False
                info.notes.append("Пустая таблица сертификатов.")
                return info
            der = fh.read(blob_length)

            info.present = True
            parsed = _parse_pkcs7(der)
            if parsed is None:
                info.verified = None
                info.notes.append("Не удалось разобрать структуру подписи PKCS#7.")
                return info
            _fill_signer(info, parsed)

            digest_name, expected_digest = _spc_digest(parsed)
            info.digest_algorithm = digest_name or info.digest_algorithm
            algo_cls = _HASH_ALGOS.get(digest_name or "")
            if algo_cls is None or expected_digest is None:
                info.verified = None
                info.notes.append("Неизвестный алгоритм хеширования подписи.")
                return info

            actual = _authenticode_digest(fh, layout, algo_cls())
            if not _const_eq(actual, expected_digest):
                info.verified = False
                info.notes.append(
                    "Хеш файла не совпадает с подписанным значением: файл изменён после подписи."
                )
                return info

            ok, note = _verify_signer(parsed, algo_cls)
            info.verified = ok
            if note:
                info.notes.append(note)
            if ok:
                info.notes.append(
                    "Подпись и хеш файла проверены математически. Цепочка доверия и статус отзыва не проверялись."
                )
            if digest_name == "sha1":
                info.notes.append("Использован устаревший алгоритм SHA-1.")
            return info
    except (OSError, struct.error, ValueError) as exc:
        info.notes.append(f"Ошибка анализа подписи: {exc}")
        return info


def _const_eq(a: bytes, b: bytes) -> bool:
    import hmac

    return hmac.compare_digest(a, b)


def _parse_pkcs7(der: bytes) -> cms.SignedData | None:
    try:
        content_info = cms.ContentInfo.load(der)
        if content_info["content_type"].native != "signed_data":
            return None
        return content_info["content"]
    except Exception:  # noqa: BLE001
        return None


def _parse_tlv(data: bytes, offset: int = 0) -> tuple[int, bytes, int] | None:
    """Разбирает один DER-элемент: (tag, value, смещение следующего элемента)."""
    if offset + 2 > len(data):
        return None
    tag = data[offset]
    offset += 1
    length = data[offset]
    offset += 1
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 4 or offset + count > len(data):
            return None
        length = int.from_bytes(data[offset : offset + count], "big")
        offset += count
    if offset + length > len(data):
        return None
    return tag, data[offset : offset + length], offset + length


def _children(value: bytes) -> list[tuple[int, bytes]]:
    result: list[tuple[int, bytes]] = []
    pos = 0
    while pos < len(value):
        item = _parse_tlv(value, pos)
        if item is None:
            break
        tag, inner, pos = item
        result.append((tag, inner))
    return result


def _spc_bytes(signed_data: cms.SignedData) -> bytes | None:
    """DER-представление SpcIndirectDataContent (для проверки message_digest)."""
    encap = signed_data["encap_content_info"]
    if encap["content_type"].dotted != SPC_INDIRECT_DATA_OID:
        return None
    parsed = encap["content"].parsed
    if isinstance(parsed, core.OctetString):
        raw = parsed.native
        return raw if isinstance(raw, bytes) else None
    if isinstance(parsed, core.Sequence):
        return parsed.dump()
    return None


def _spc_digest(signed_data: cms.SignedData) -> tuple[str | None, bytes | None]:
    """Извлекает алгоритм и значение хеша из SpcIndirectDataContent."""
    try:
        raw = _spc_bytes(signed_data)
        if raw is None:
            return None, None
        outer = _parse_tlv(raw)
        if outer is None or outer[0] != 0x30:
            return None, None
        items = _children(outer[1])
        if len(items) < 2 or items[1][0] != 0x30:
            return None, None
        digest_info = _children(items[1][1])
        if len(digest_info) < 2 or digest_info[1][0] != 0x04:
            return None, None
        algorithm_der = bytes([0x30, len(digest_info[0][1])]) + digest_info[0][1]
        algorithm = algos.DigestAlgorithm.load(algorithm_der)
        name = algorithm["algorithm"].native
        return str(name), digest_info[1][1]
    except Exception:  # noqa: BLE001
        return None, None


def _name_to_text(name) -> str:  # type: ignore[no-untyped-def]
    try:
        parts: list[str] = []
        for rdn in name.chosen:
            for attr in rdn:
                parts.append(f"{attr['type'].native}={attr['value'].native}")
        return ", ".join(parts)
    except Exception:  # noqa: BLE001
        return ""


def _common_name(name) -> str:  # type: ignore[no-untyped-def]
    try:
        values = name.native
        for key in ("common_name", "organization_name"):
            if values.get(key):
                return str(values[key])
    except Exception:  # noqa: BLE001
        pass
    return _name_to_text(name)


def _fill_signer(info: SignatureInfo, signed_data: cms.SignedData) -> None:
    try:
        certs = [choice.chosen for choice in signed_data["certificates"] if choice.name == "certificate"]
        signer_infos = list(signed_data["signer_infos"])
        if not certs or not signer_infos:
            return
        sid = signer_infos[0]["sid"]
        cert = _match_certificate(certs, sid)
        if cert is None:
            return
        info.signer = _common_name(cert.subject)
        info.issuer = _common_name(cert.issuer)
        info.thumbprint = hashlib.sha256(cert.dump()).hexdigest()
    except Exception:  # noqa: BLE001
        return


def _match_certificate(certs: list, sid) -> Any:  # type: ignore[no-untyped-def]
    try:
        if sid.name == "issuer_and_serial_number":
            target = sid.chosen
            for cert in certs:
                if cert.issuer == target["issuer"] and cert.serial_number == target["serial_number"]:
                    return cert
        elif sid.name == "subject_key_identifier":
            key_id = sid.chosen.native
            for cert in certs:
                if cert.key_identifier == key_id:
                    return cert
    except Exception:  # noqa: BLE001
        return None
    return certs[0] if len(certs) == 1 else None


def _signed_attrs_der(signed_attrs) -> bytes:  # type: ignore[no-untyped-def]
    """DER-кодировка SET OF Attribute (именно она подписывается).

    В SignerInfo атрибуты хранятся с неявным тегом [0]; для проверки подписи
    нужен исходный тег SET OF (0x31).
    """
    try:
        return signed_attrs.untag().dump()
    except Exception:  # noqa: BLE001
        raw = signed_attrs.dump()
        if raw and raw[0] == 0xA0:
            return b"\x31" + raw[1:]
        return raw


def _verify_signer(signed_data: cms.SignedData, algo_cls) -> tuple[bool, str]:  # type: ignore[no-untyped-def]
    try:
        signer_infos = list(signed_data["signer_infos"])
        if not signer_infos:
            return False, "В подписи нет информации о подписанте."
        signer_info = signer_infos[0]
        signed_attrs = signer_info["signed_attrs"]
        if signed_attrs is None or len(signed_attrs) == 0:
            return False, "Подпись не содержит подписанных атрибутов."
        attrs_der = _signed_attrs_der(signed_attrs)

        # message_digest должен совпадать с хешем содержимого SpcIndirectDataContent
        content_bytes = _spc_bytes(signed_data)
        if content_bytes is None:
            return False, "Не удалось получить содержимое подписи."
        algo = algo_cls()
        md = hashlib.new(algo.name)
        md.update(content_bytes)
        message_digest = None
        for attr in signed_attrs:
            if attr["type"].native == "message_digest":
                message_digest = attr["values"][0].native
                break
        if not isinstance(message_digest, bytes) or not _const_eq(md.digest(), message_digest):
            return False, "Атрибут message_digest не соответствует содержимому подписи."

        certs = [choice.chosen for choice in signed_data["certificates"] if choice.name == "certificate"]
        cert = _match_certificate(certs, signer_info["sid"])
        if cert is None:
            return False, "Сертификат подписанта не найден в подписи."
        public_key = serialization.load_der_public_key(cert.public_key.dump())
        signature = signer_info["signature"].native
        if isinstance(public_key, rsa.RSAPublicKey):
            public_key.verify(signature, attrs_der, padding.PKCS1v15(), algo)
        elif isinstance(public_key, ec.EllipticCurvePublicKey):
            public_key.verify(signature, attrs_der, ec.ECDSA(algo))
        else:
            return False, "Неподдерживаемый тип ключа подписанта."
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, f"Подпись не прошла проверку: {type(exc).__name__}"


# --- MSI ---


def _inspect_msi(path: Path) -> SignatureInfo:
    info = SignatureInfo(format="msi")
    try:
        import olefile

        with olefile.OleFileIO(str(path)) as ole:  # type: ignore[attr-defined]
            names = {"/".join(parts) for parts in ole.listdir(streams=True, storages=False)}
        has_signature = any(name.endswith("DigitalSignature") for name in names)
        info.present = has_signature
        if has_signature:
            info.verified = None
            info.notes.append(
                "Подпись MSI обнаружена. Её проверку выполняет Windows при открытии установщика."
            )
        else:
            info.verified = False
            info.notes.append("Цифровая подпись отсутствует.")
    except Exception as exc:  # noqa: BLE001
        info.notes.append(f"Не удалось прочитать MSI: {exc}")
    return info


# --- MSIX ---


def _inspect_msix(path: Path) -> SignatureInfo:
    """ZIP-контейнер: подпись есть только у MSIX (AppxSignature.p7x)."""
    try:
        import zipfile

        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            if MSIX_SIGNATURE_ENTRY not in names:
                return SignatureInfo(format="zip", present=False, verified=False)
            raw = archive.read(MSIX_SIGNATURE_ENTRY)
    except Exception:  # noqa: BLE001
        return SignatureInfo(format="zip", present=False, verified=False)

    info = SignatureInfo(format="msix", present=True)
    if raw[:4] == b"PKCX":
        raw = raw[4:]
    parsed = _parse_pkcs7(raw)
    if parsed is not None:
        _fill_signer(info, parsed)
    info.verified = None
    info.notes.append("Подпись MSIX обнаружена. Целостность пакета проверяет Windows при установке.")
    return info
