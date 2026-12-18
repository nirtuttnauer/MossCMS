"""Two-step sign-in: authenticator-app codes (RFC 6238), recovery codes, and the ticket between the steps.

A password or provider sign-in for an account with two-step sign-in turned on does not
create a session. It returns a short-lived ticket instead, and the session is created
only after a current authenticator code or an unused recovery code is supplied with it.

Wrong codes are counted per account in the database, so the count survives restarts and is
shared by every worker. After MAX_FAILURES wrong codes in a row the account's code step is
locked for LOCK_MINUTES and its pending tickets are deleted; a correct code resets the count.
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import timedelta
from urllib.parse import quote

from sqlalchemy import delete

from .models import Token, User, now
from .security import digest

TOTP_DIGITS = 6
TOTP_PERIOD = 30
TOTP_WINDOW = 1
TICKET_KIND = "mfa"
TICKET_MINUTES = 5
RECOVERY_CODE_COUNT = 10
ISSUER = "MossCMS"
MAX_FAILURES = 5
LOCK_MINUTES = 15


def new_totp_secret() -> str:
    """160 random bits, base32 without padding, the form authenticator apps accept."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _key(secret: str) -> bytes:
    return base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)


def totp_code(secret: str, step: int) -> str:
    mac = hmac.new(_key(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    value = struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**TOTP_DIGITS).zfill(TOTP_DIGITS)


def current_step(at: float | None = None) -> int:
    return int((time.time() if at is None else at) // TOTP_PERIOD)


def _clean(code: str) -> str:
    return "".join(code.split()).replace("-", "").lower()


def match_totp(secret: str, code: str, last_step: int | None = None, at: float | None = None) -> int | None:
    """The time step the code belongs to, or None. Steps at or before last_step are refused (no replay)."""
    code = _clean(code)
    if len(code) != TOTP_DIGITS or not code.isdigit():
        return None
    step = current_step(at)
    for candidate in range(step - TOTP_WINDOW, step + TOTP_WINDOW + 1):
        if last_step is not None and candidate <= last_step:
            continue
        if hmac.compare_digest(totp_code(secret, candidate), code):
            return candidate
    return None


def provisioning_uri(secret: str, email: str) -> str:
    label = quote(f"{ISSUER}:{email}")
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer={ISSUER}"
        f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_PERIOD}"
    )


def new_recovery_codes() -> tuple[list[str], list[str]]:
    """Codes to show once, and the digests to store."""
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    codes = []
    for _ in range(RECOVERY_CODE_COUNT):
        raw = "".join(secrets.choice(alphabet) for _ in range(10))
        codes.append(raw[:5] + "-" + raw[5:])
    return codes, [digest(_clean(code)) for code in codes]


def two_factor_enabled(user: User | None) -> bool:
    return bool(user is not None and user.totp_secret)


def has_password(user: User) -> bool:
    """Accounts made by a sign-in provider have no password to confirm with."""
    return bool(user.password_hash and user.password_hash.startswith("scrypt$"))


def locked(user: User) -> bool:
    return bool(user.mfa_locked_until and user.mfa_locked_until > now())


def record_failure(session, user: User) -> bool:
    """Count one wrong code. Returns True when this failure locks the account's code step."""
    user.mfa_failures = (user.mfa_failures or 0) + 1
    if user.mfa_failures < MAX_FAILURES:
        return False
    # The count stays at the limit after the lock ends, so each later wrong code locks again.
    user.mfa_locked_until = now() + timedelta(minutes=LOCK_MINUTES)
    session.execute(delete(Token).where(Token.kind == TICKET_KIND, Token.user_id == user.id))
    return True


def record_success(user: User) -> None:
    user.mfa_failures = 0
    user.mfa_locked_until = None


def verify_second_factor(user: User, code: str) -> str | None:
    """Accept a current authenticator code or consume one recovery code. Returns the method used."""
    if not user.totp_secret or not isinstance(code, str):
        return None
    step = match_totp(user.totp_secret, code, user.totp_last_step)
    if step is not None:
        user.totp_last_step = step
        return "totp"
    remaining = list(user.recovery_codes or [])
    supplied = digest(_clean(code))
    for stored in remaining:
        if hmac.compare_digest(stored, supplied):
            remaining.remove(stored)
            user.recovery_codes = remaining
            return "recovery"
    return None


def issue_ticket(session, user: User) -> str:
    raw = secrets.token_urlsafe(32)
    session.add(
        Token(id=digest(raw), kind=TICKET_KIND, user_id=user.id, expires_at=now() + timedelta(minutes=TICKET_MINUTES))
    )
    return raw


def disable(user: User) -> None:
    user.totp_secret = None
    user.totp_pending = None
    user.totp_last_step = None
    user.recovery_codes = None
    record_success(user)
