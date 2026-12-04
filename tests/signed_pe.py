"""Вспомогательные функции для тестов: минимальный PE и его подпись Authenticode."""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import struct

from asn1crypto import algos, cms, core, x509
from cryptography import x509 as cx509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from arcverify.authenticode import SPC_INDIRECT_DATA_OID, _authenticode_digest, _read_pe_layout

OPT_START = 0x80 + 24
HEADERS_SIZE = 0x200


def build_pe(payload: bytes = b"ARC test payload") -> bytes:
    """Создаёт минимальный PE32+ (не исполняемый, но structurally корректный)."""
    dos = bytearray(64)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x80)
    stub = b"\x00" * (0x80 - 64)
    coff = struct.pack("<HHIIIHH", 0x8664, 1, 0, 0, 0, 240, 0x0022)
    opt = bytearray(240)
    struct.pack_into("<H", opt, 0, 0x20B)
    struct.pack_into("<I", opt, 60, HEADERS_SIZE)
    struct.pack_into("<I", opt, 108, 16)
    section = bytearray(40)
    section[0:8] = b".text\x00\x00\x00"
    struct.pack_into("<I", section, 8, len(payload))
    struct.pack_into("<I", section, 12, 0x1000)
    struct.pack_into("<I", section, 16, len(payload))
    struct.pack_into("<I", section, 20, HEADERS_SIZE)
    struct.pack_into("<I", section, 36, 0x60000020)
    headers = bytes(dos) + stub + b"PE\0\0" + coff + bytes(opt) + bytes(section)
    headers += b"\x00" * (HEADERS_SIZE - len(headers))
    return headers + payload


def make_certificate(cn: str = "ARC Test Publisher", org: str = "ARC Tests") -> tuple:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = cx509.Name(
        [
            cx509.NameAttribute(NameOID.COUNTRY_NAME, "FI"),
            cx509.NameAttribute(NameOID.ORGANIZATION_NAME, org),
            cx509.NameAttribute(NameOID.COMMON_NAME, cn),
        ]
    )
    now = dt.datetime.now(dt.UTC)
    cert = (
        cx509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(cx509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=365))
        .add_extension(cx509.ExtendedKeyUsage([cx509.ExtendedKeyUsageOID.CODE_SIGNING]), critical=False)
        .sign(key, hashes.SHA256())
    )
    return cert, key


def _der(tag: int, content: bytes) -> bytes:
    if len(content) < 0x80:
        return bytes([tag, len(content)]) + content
    length = len(content).to_bytes((len(content).bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(length)]) + length + content


def _spc_content(digest: bytes, algorithm: str = "sha256") -> bytes:
    """SpcIndirectDataContent: [SpcAttributeTypeAndOptionalValue, DigestInfo]."""
    oid = core.ObjectIdentifier
    attribute = _der(
        0x30, oid("1.3.6.1.4.1.311.2.1.15").dump() + _der(0x30, oid("1.3.6.1.4.1.311.2.1.25").dump())
    )
    digest_info = _der(0x30, algos.DigestAlgorithm({"algorithm": algorithm}).dump() + _der(0x04, digest))
    return _der(0x30, attribute + digest_info)


def sign_pe(pe: bytes, cert, key, algorithm: str = "sha256") -> bytes:
    """Добавляет к PE подпись Authenticode (PKCS#7) и возвращает подписанный файл."""
    layout = _read_pe_layout(io.BytesIO(pe))
    assert layout is not None
    digest = _authenticode_digest(io.BytesIO(pe), layout, hashes.SHA256())
    spc_der = _spc_content(digest, algorithm)

    asn1_cert = x509.Certificate.load(cert.public_bytes(serialization.Encoding.DER))
    signed_attrs = cms.CMSAttributes(
        [
            {"type": "content_type", "values": [SPC_INDIRECT_DATA_OID]},
            {"type": "message_digest", "values": [core.OctetString(hashlib.sha256(spc_der).digest())]},
            {
                "type": "signing_time",
                "values": [
                    cms.Time({"utc_time": core.UTCTime(dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC))})
                ],
            },
        ]
    )
    signature = key.sign(signed_attrs.dump(), _padding(), hashes.SHA256())
    signer_info = cms.SignerInfo(
        {
            "version": "v1",
            "sid": cms.SignerIdentifier(
                {
                    "issuer_and_serial_number": cms.IssuerAndSerialNumber(
                        {"issuer": asn1_cert.issuer, "serial_number": asn1_cert.serial_number}
                    )
                }
            ),
            "digest_algorithm": algos.DigestAlgorithm({"algorithm": "sha256"}),
            "signed_attrs": signed_attrs,
            "signature_algorithm": algos.SignedDigestAlgorithm({"algorithm": "rsassa_pkcs1v15"}),
            "signature": signature,
        }
    )
    # Собираем SignedData вручную: содержимое SpcIndirectDataContent кодируется
    # как [0] EXPLICIT OCTET STRING — так его записывает Authenticode.
    version = core.Integer(1).dump()
    digest_algos = cms.DigestAlgorithms([algos.DigestAlgorithm({"algorithm": "sha256"})]).dump()
    encap = _der(
        0x30,
        core.ObjectIdentifier(SPC_INDIRECT_DATA_OID).dump() + _der(0xA0, _der(0x04, spc_der)),
    )
    certs_set = cms.CertificateSet([cms.CertificateChoices({"certificate": asn1_cert})]).dump()
    certificates = b"\xa0" + certs_set[1:]
    signer_infos = cms.SignerInfos([signer_info]).dump()
    signed_data_der = _der(0x30, version + digest_algos + encap + certificates + signer_infos)
    der = _der(
        0x30,
        core.ObjectIdentifier("1.2.840.113549.1.7.2").dump() + _der(0xA0, signed_data_der),
    )

    entry_length = 8 + len(der)
    padding_len = (-entry_length) % 8
    table = struct.pack("<IHH", entry_length + padding_len, 0x0200, 0x0002) + der + b"\x00" * padding_len
    signed = bytearray(pe)
    offset = len(signed)
    signed += table
    struct.pack_into("<II", signed, OPT_START + 112 + 32, offset, len(table))
    return bytes(signed)


def _padding():
    from cryptography.hazmat.primitives.asymmetric import padding

    return padding.PKCS1v15()
