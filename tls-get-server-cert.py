#!/usr/bin/env python3
"""
usage: tls-get-server-cert.py HOST [PORT]

Get the TLS server certificate for HOST. Verify it, and print JSON info about
the certificate to stdout.

This is useful for certificate pinning or hardcoding HTTPS cert fingerprints.

For example:

    tls-get-server-cert.py accounts.google.com
{
  "host": "accounts.google.com",
  "port": 443,
  "success": true,
  "exception": null,
  "error": null,
  "digest_sha1": "9e3ff6d0b89dc0bdba37c713e5978fd8aacd4225",
  "digest_sha256": "3c1848935992b08c2c0b308a62fd5cfcb82308cbda061d9b2861417027566d96",
  "subject_alt_names": [
    "DNS:accounts.google.com",
    "DNS:*.partner.android.com"
  ],
  "issuer": "countryName=US/organizationName=Google Trust Services/commonName=WR2",
  "not_before": "Jul  7 08:35:56 2025 GMT",
  "not_after": "Sep 29 08:35:55 2025 GMT",
  "public_key": {
    "algorithm": "EC",
    "key_size": 256,
    "curve": "secp256r1"
  }
}
"""

import hashlib
import json
import socket
import ssl
import sys

from dataclasses import asdict, dataclass


@dataclass
class PublicKeyInfo:
    algorithm: str | None = None
    key_size: int | None = None
    curve: str | None = None


@dataclass
class Result:
    host: str
    port: int
    success: bool
    exception: str | None = None
    error: str | None = None
    digest_sha1: str | None = None
    digest_sha256: str | None = None
    subject_alt_names: list[str] | None = None
    issuer: list[str] | None = None
    not_before: str | None = None
    not_after: str | None = None
    public_key: PublicKeyInfo | None = None


_EC_CURVES: dict[str, tuple[str, int]] = {
    "1.2.840.10045.3.1.7": ("secp256r1", 256),
    "1.3.132.0.34": ("secp384r1", 384),
    "1.3.132.0.35": ("secp521r1", 521),
    "1.3.132.0.10": ("secp256k1", 256),
    "1.2.840.10045.3.1.1": ("secp192r1", 192),
    "1.3.132.0.33": ("secp224r1", 224),
    "1.3.36.3.3.2.8.1.1.7": ("brainpoolP256r1", 256),
    "1.3.36.3.3.2.8.1.1.11": ("brainpoolP384r1", 384),
    "1.3.36.3.3.2.8.1.1.13": ("brainpoolP512r1", 512),
}


def check_ssl_certificate(hostname: str, port: int = 443) -> Result:
    """
    Return a dict of info containing the certificate info and SHA1 and SHA256
    certificate digests.
    """

    data = Result(
        host=hostname,
        port=port,
        success=False,
    )

    cert = None
    info = None

    try:
        context = ssl.create_default_context()
        with socket.create_connection((hostname, port)) as sock:
            with context.wrap_socket(sock, server_hostname=hostname) as ssock:
                cert = ssock.getpeercert(binary_form=True)
                info = ssock.getpeercert()

    except Exception as e:
        if e.__class__.__module__:
            data.exception = e.__class__.__module__ + "." +  e.__class__.__name__
        else:
            data.exception = e.__class__.__name__
        data.error = str(e)
        return data

    data.digest_sha1 = hashlib.sha1(cert).hexdigest()
    data.digest_sha256 = hashlib.sha256(cert).hexdigest()

    data.subject_alt_names = [':'.join(parts) for parts in info['subjectAltName']]
    data.not_before = info['notBefore']
    data.not_after = info['notAfter']
    data.issuer = '/'.join(format_subject(i) for i in info['issuer'])
    data.public_key = parse_public_key_info(cert)

    data.success = True

    return data


def _read_der_tlv(data: bytes, offset: int) -> tuple[int, bytes, int]:
    """Read one ASN.1 DER TLV element and return (tag, value_bytes, next_offset)."""
    tag = data[offset]
    pos = offset + 1
    if tag & 0x1F == 0x1F:
        tag_val = tag
        while True:
            b = data[pos]
            pos += 1
            tag_val = (tag_val << 7) | (b & 0x7F)
            if not (b & 0x80):
                break
        tag = tag_val

    length_byte = data[pos]
    pos += 1
    if length_byte < 0x80:
        length = length_byte
    else:
        num_octets = length_byte & 0x7F
        if num_octets == 0:
            raise ValueError("Indefinite-length DER encoding is not supported")
        length = int.from_bytes(data[pos:pos + num_octets], "big")
        pos += num_octets

    end = pos + length
    if end > len(data):
        raise ValueError("Truncated DER element")
    return tag, data[pos:end], end


def _decode_oid(oid_bytes: bytes) -> str:
    """Decode DER OID content bytes into dotted decimal notation."""
    if not oid_bytes:
        return ""
    first = oid_bytes[0]
    arcs = [first // 40, first % 40]
    val = 0
    for b in oid_bytes[1:]:
        val = (val << 7) | (b & 0x7F)
        if not (b & 0x80):
            arcs.append(val)
            val = 0
    return ".".join(str(a) for a in arcs)


def parse_public_key_info(cert_der: bytes) -> PublicKeyInfo:
    """Extract public key algorithm, bit size, and curve from DER-encoded X.509 cert."""
    _, cert_seq, _ = _read_der_tlv(cert_der, 0)
    _, tbs, _ = _read_der_tlv(cert_seq, 0)

    pos = 0
    tag, _, next_pos = _read_der_tlv(tbs, pos)
    if tag == 0xA0:  # optional explicit [0] version
        pos = next_pos
    for _ in range(5):  # serialNumber, signature, issuer, validity, subject
        _, _, pos = _read_der_tlv(tbs, pos)

    _, spki, _ = _read_der_tlv(tbs, pos)
    _, alg_seq, spki_pos = _read_der_tlv(spki, 0)
    _, pub_bitstring, _ = _read_der_tlv(spki, spki_pos)
    pub_bytes = pub_bitstring[1:] if pub_bitstring else b""

    _, alg_oid_bytes, alg_pos = _read_der_tlv(alg_seq, 0)
    alg_oid = _decode_oid(alg_oid_bytes)
    params_tag, params_val = (None, b"")
    if alg_pos < len(alg_seq):
        params_tag, params_val, _ = _read_der_tlv(alg_seq, alg_pos)

    if alg_oid in ("1.2.840.113549.1.1.1", "1.2.840.113549.1.1.10"):
        _, rsa_seq, _ = _read_der_tlv(pub_bytes, 0)
        _, modulus_bytes, _ = _read_der_tlv(rsa_seq, 0)
        return PublicKeyInfo(
            algorithm="RSA",
            key_size=int.from_bytes(modulus_bytes, "big").bit_length(),
        )

    if alg_oid == "1.2.840.10045.2.1":
        curve = None
        key_size = None
        if params_tag == 0x06:
            curve_oid = _decode_oid(params_val)
            if curve_oid in _EC_CURVES:
                curve, key_size = _EC_CURVES[curve_oid]
            else:
                curve = curve_oid
        if key_size is None and pub_bytes.startswith(b"\x04") and len(pub_bytes) > 1:
            key_size = ((len(pub_bytes) - 1) // 2) * 8
        return PublicKeyInfo(algorithm="EC", key_size=key_size, curve=curve)

    if alg_oid == "1.3.101.112":
        return PublicKeyInfo(algorithm="Ed25519", key_size=256)

    if alg_oid == "1.3.101.113":
        return PublicKeyInfo(algorithm="Ed448", key_size=448)

    if alg_oid == "1.2.840.10040.4.1":
        key_size = None
        if params_tag == 0x30:
            _, p_bytes, _ = _read_der_tlv(params_val, 0)
            key_size = int.from_bytes(p_bytes, "big").bit_length()
        return PublicKeyInfo(algorithm="DSA", key_size=key_size)

    return PublicKeyInfo(algorithm=alg_oid)


def format_subject(subj_list) -> str:
    return ', '.join('='.join(parts) for parts in subj_list)


if __name__ == "__main__":
    if len(sys.argv) < 2 or len(sys.argv) > 3:
        print(__doc__.strip())
        sys.exit(1)

    hostname = sys.argv[1]

    port = 443
    if len(sys.argv) >= 3:
        port = int(sys.argv[2])

    res = check_ssl_certificate(hostname=hostname, port=port)

    json.dump(asdict(res), sys.stdout, indent=2)
    sys.stdout.write("\n")

    if res.success:
        sys.exit()
    else:
        sys.exit(2)
