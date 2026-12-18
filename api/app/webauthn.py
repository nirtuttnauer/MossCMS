"""WebAuthn (passkey) verification without a third-party WebAuthn library.

Registration asks for attestation "none", so only the credential's public key is kept and
the attestation statement is not checked. Every ceremony checks the challenge, the origin,
the relying-party id hash, and that the authenticator verified the user (UV flag).
Supported keys: ES256 (P-256), EdDSA (Ed25519) and RS256.
"""

import base64
import hashlib
import hmac
import json
import struct
from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa

ES256, EDDSA, RS256 = -7, -8, -257
SUPPORTED_ALGORITHMS = (ES256, EDDSA, RS256)
FLAG_UP, FLAG_UV, FLAG_AT = 0x01, 0x04, 0x40


class WebAuthnError(Exception):
    pass


def b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def b64url_decode(value: str) -> bytes:
    if not isinstance(value, str) or len(value) > 20000:
        raise WebAuthnError("Malformed passkey response.")
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError) as error:
        raise WebAuthnError("Malformed passkey response.") from error


def cbor_decode(data: bytes, offset: int = 0, depth: int = 0):
    """Decode one CBOR item (the subset authenticators use). Returns (value, next offset)."""
    if depth > 16 or offset >= len(data):
        raise WebAuthnError("Malformed passkey data.")
    initial = data[offset]
    major, info = initial >> 5, initial & 0x1F
    offset += 1
    if info < 24:
        argument = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if offset + size > len(data):
            raise WebAuthnError("Malformed passkey data.")
        argument = int.from_bytes(data[offset : offset + size], "big")
        offset += size
    else:
        raise WebAuthnError("Unsupported passkey data.")
    if major == 0:
        return argument, offset
    if major == 1:
        return -1 - argument, offset
    if major in (2, 3):
        end = offset + argument
        if end > len(data):
            raise WebAuthnError("Malformed passkey data.")
        chunk = data[offset:end]
        if major == 2:
            return chunk, end
        try:
            return chunk.decode(), end
        except UnicodeDecodeError as error:
            raise WebAuthnError("Malformed passkey data.") from error
    if major == 4:
        items = []
        for _ in range(argument):
            item, offset = cbor_decode(data, offset, depth + 1)
            items.append(item)
        return items, offset
    if major == 5:
        mapping = {}
        for _ in range(argument):
            key, offset = cbor_decode(data, offset, depth + 1)
            if isinstance(key, (list, dict)):
                raise WebAuthnError("Malformed passkey data.")
            mapping[key], offset = cbor_decode(data, offset, depth + 1)
        return mapping, offset
    if major == 7 and info in (20, 21, 22):
        return {20: False, 21: True, 22: None}[info], offset
    raise WebAuthnError("Unsupported passkey data.")


def cose_public_key(cose: dict) -> tuple[str, int]:
    """SubjectPublicKeyInfo (base64url DER) and algorithm for a COSE_Key."""
    if not isinstance(cose, dict):
        raise WebAuthnError("Unsupported passkey key.")
    kty, alg = cose.get(1), cose.get(3)
    key: ec.EllipticCurvePublicKey | ed25519.Ed25519PublicKey | rsa.RSAPublicKey
    try:
        if kty == 2 and alg == ES256 and cose.get(-1) == 1:
            x, y = cose.get(-2), cose.get(-3)
            if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == len(y) == 32):
                raise WebAuthnError("Unsupported passkey key.")
            key = ec.EllipticCurvePublicNumbers(
                int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()
            ).public_key()
        elif kty == 1 and alg == EDDSA and cose.get(-1) == 6:
            x = cose.get(-2)
            if not (isinstance(x, bytes) and len(x) == 32):
                raise WebAuthnError("Unsupported passkey key.")
            key = ed25519.Ed25519PublicKey.from_public_bytes(x)
        elif kty == 3 and alg == RS256:
            n, e = cose.get(-1), cose.get(-2)
            if not (isinstance(n, bytes) and isinstance(e, bytes) and len(n) >= 256):
                raise WebAuthnError("Unsupported passkey key.")
            key = rsa.RSAPublicNumbers(int.from_bytes(e, "big"), int.from_bytes(n, "big")).public_key()
        else:
            raise WebAuthnError("This passkey uses an unsupported algorithm.")
    except ValueError as error:
        raise WebAuthnError("Unsupported passkey key.") from error
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return b64url_encode(der), alg


def verify_signature(public_key: str, algorithm: int, signature: bytes, signed: bytes) -> None:
    key = serialization.load_der_public_key(b64url_decode(public_key))
    try:
        if algorithm == ES256 and isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        elif algorithm == EDDSA and isinstance(key, ed25519.Ed25519PublicKey):
            key.verify(signature, signed)
        elif algorithm == RS256 and isinstance(key, rsa.RSAPublicKey):
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
        else:
            raise WebAuthnError("This passkey uses an unsupported algorithm.")
    except InvalidSignature as error:
        raise WebAuthnError("The passkey signature is not valid.") from error


@dataclass
class AuthenticatorData:
    rp_id_hash: bytes
    flags: int
    sign_count: int
    credential_id: bytes | None = None
    credential_key: dict | None = None


def parse_authenticator_data(data: bytes) -> AuthenticatorData:
    if len(data) < 37:
        raise WebAuthnError("Malformed passkey data.")
    rp_id_hash, flags = data[:32], data[32]
    (sign_count,) = struct.unpack(">I", data[33:37])
    parsed = AuthenticatorData(rp_id_hash, flags, sign_count)
    if flags & FLAG_AT:
        if len(data) < 55:
            raise WebAuthnError("Malformed passkey data.")
        (length,) = struct.unpack(">H", data[53:55])
        if length == 0 or length > 1023 or 55 + length > len(data):
            raise WebAuthnError("Malformed passkey data.")
        parsed.credential_id = data[55 : 55 + length]
        parsed.credential_key, _ = cbor_decode(data, 55 + length)
    return parsed


def relying_party(public_url: str, origins: list[str]) -> tuple[str, set[str]]:
    """The relying-party id (the public host) and the origins allowed to run ceremonies for it."""
    parsed = urlsplit(public_url)
    rp_id = (parsed.hostname or "localhost").lower()
    allowed = {f"{parsed.scheme}://{parsed.netloc}".lower()}
    for origin in origins:
        host = (urlsplit(origin).hostname or "").lower()
        if host == rp_id or host.endswith("." + rp_id):
            allowed.add(origin.rstrip("/").lower())
    return rp_id, allowed


def client_data(encoded: str, ceremony: str, allowed_origins: set[str]) -> tuple[str, bytes]:
    """Check clientDataJSON; returns the challenge it carries and the raw bytes."""
    raw = b64url_decode(encoded)
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise WebAuthnError("Malformed passkey response.") from error
    if not isinstance(data, dict) or data.get("type") != ceremony:
        raise WebAuthnError("Unexpected passkey response.")
    if str(data.get("origin", "")).lower() not in allowed_origins:
        raise WebAuthnError("This passkey response came from another site.")
    if data.get("crossOrigin") is True:
        raise WebAuthnError("This passkey response came from another site.")
    challenge = data.get("challenge")
    if not isinstance(challenge, str) or not challenge:
        raise WebAuthnError("Malformed passkey response.")
    return challenge, raw


def check_flags(auth: AuthenticatorData, rp_id: str) -> None:
    if not hmac.compare_digest(auth.rp_id_hash, hashlib.sha256(rp_id.encode()).digest()):
        raise WebAuthnError("This passkey belongs to another site.")
    if not auth.flags & FLAG_UP or not auth.flags & FLAG_UV:
        raise WebAuthnError("Your device must verify you (PIN, fingerprint or face) to use a passkey.")


def verify_registration(attestation_object: str, rp_id: str) -> tuple[str, str, int, int]:
    """Credential id (base64url), public key, algorithm and sign count from a registration response."""
    attestation, _ = cbor_decode(b64url_decode(attestation_object))
    if not isinstance(attestation, dict) or not isinstance(attestation.get("authData"), bytes):
        raise WebAuthnError("Malformed passkey response.")
    auth = parse_authenticator_data(attestation["authData"])
    check_flags(auth, rp_id)
    if auth.credential_id is None or auth.credential_key is None:
        raise WebAuthnError("The passkey response did not include a credential.")
    public_key, algorithm = cose_public_key(auth.credential_key)
    return b64url_encode(auth.credential_id), public_key, algorithm, auth.sign_count


def verify_assertion(
    authenticator_data: str,
    client_data_raw: bytes,
    signature: str,
    rp_id: str,
    public_key: str,
    algorithm: int,
    stored_count: int,
) -> int:
    """Check a sign-in signature. Returns the new sign count."""
    data = b64url_decode(authenticator_data)
    auth = parse_authenticator_data(data)
    check_flags(auth, rp_id)
    verify_signature(public_key, algorithm, b64url_decode(signature), data + hashlib.sha256(client_data_raw).digest())
    if (auth.sign_count or stored_count) and auth.sign_count <= stored_count:
        raise WebAuthnError("This passkey may have been copied. Remove it and add it again.")
    return auth.sign_count
