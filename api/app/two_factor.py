"""Account security routes: two-step sign-in with an authenticator app, recovery codes, and passkeys."""

import hmac
import secrets
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from . import mfa
from .accounts import rate_limit, session_response
from .models import Passkey, Token, User, now
from .security import CmsError, audit, check_password, client_address, digest, identify
from .webauthn import (
    SUPPORTED_ALGORITHMS,
    WebAuthnError,
    b64url_encode,
    client_data,
    relying_party,
    verify_assertion,
    verify_registration,
)

router = APIRouter()
CHALLENGE_KIND = "webauthn"
CHALLENGE_MINUTES = 5
MAX_PASSKEYS = 20
STEP_UP_SCOPE = "step-up:"
LOCKED = f"Too many wrong codes or passwords. Try again in {mfa.LOCK_MINUTES} minutes."
WRONG_CODE = "That code is not valid. Use a current code from your authenticator app or a recovery code."
WRONG_PASSWORD = "That password is not correct."


class Code(BaseModel):
    code: str = Field(min_length=1, max_length=40)


class SecondStep(Code):
    ticket: str = Field(min_length=1, max_length=256)


class Enable(Code):
    password: str | None = Field(default=None, min_length=1, max_length=128)


class StepUp(BaseModel):
    """Proof that the account holder is present: a code when two-step sign-in is on, else the password."""

    code: str | None = Field(default=None, min_length=1, max_length=40)
    password: str | None = Field(default=None, min_length=1, max_length=128)


class RegistrationResponse(BaseModel):
    client_data_json: str = Field(alias="clientDataJSON", max_length=20000)
    attestation_object: str = Field(alias="attestationObject", max_length=20000)


class Registration(BaseModel):
    name: str = Field(default="Passkey", min_length=1, max_length=100)
    response: RegistrationResponse


class AssertionResponse(BaseModel):
    client_data_json: str = Field(alias="clientDataJSON", max_length=20000)
    authenticator_data: str = Field(alias="authenticatorData", max_length=20000)
    signature: str = Field(max_length=20000)
    user_handle: str | None = Field(default=None, alias="userHandle", max_length=200)


class Assertion(BaseModel):
    id: str = Field(min_length=1, max_length=1400)
    response: AssertionResponse


def account(request, session, write=True):
    """The signed-in user, without a workspace. Writes need the session's CSRF header."""
    if request.app.state.settings.skip_auth:
        raise CmsError("Sign-in is turned off on this server, so account security settings are unavailable.")
    c = identify(request, session, project=False)
    if write and not hmac.compare_digest(c["token"].csrf, request.headers.get("x-moss-csrf", "")):
        raise HTTPException(403, "Invalid CSRF token.")
    return c


def security_summary(session, user):
    keys = session.scalars(select(Passkey).where(Passkey.user_id == user.id).order_by(Passkey.created_at)).all()
    return {
        "twoFactor": mfa.two_factor_enabled(user),
        "hasPassword": mfa.has_password(user),
        "recoveryCodesLeft": len(user.recovery_codes or []) if mfa.two_factor_enabled(user) else 0,
        "passkeys": [
            {
                "id": key.id,
                "name": key.name,
                "createdAt": key.created_at.isoformat() + "Z",
                "lastUsedAt": key.last_used_at.isoformat() + "Z" if key.last_used_at else None,
            }
            for key in keys
        ],
    }


def step_up(session, user, code=None, password=None):
    """Check the account's strongest factor again: a code when two-step sign-in is on, else the password.

    Returns (method, None) or (None, error). A failure is counted on the account, so the caller
    must let the transaction commit before raising the error.
    """
    session.refresh(user, with_for_update=True)
    if mfa.locked(user):
        return None, HTTPException(429, LOCKED)
    if mfa.two_factor_enabled(user):
        method, wrong = (mfa.verify_second_factor(user, code) if code else None), WRONG_CODE
    else:
        method = "password" if password and check_password(password, user.password_hash) else None
        wrong = WRONG_PASSWORD
    if method:
        mfa.record_success(user)
        return method, None
    if mfa.record_failure(session, user):
        return None, HTTPException(429, LOCKED)
    return None, CmsError(wrong)


@router.get("/auth/security")
def security(request: Request):
    with request.app.state.db() as session:
        c = account(request, session, write=False)
        return security_summary(session, c["user"])


@router.post("/auth/login/mfa")
def second_step(body: SecondStep, request: Request, response: Response):
    rate_limit("mfa:" + client_address(request), request)
    with request.app.state.db.begin() as session:
        ticket = session.scalar(select(Token).where(Token.id == digest(body.ticket)).with_for_update())
        if not ticket or ticket.kind != mfa.TICKET_KIND or ticket.expires_at <= now():
            raise HTTPException(401, "This sign-in step expired. Sign in again.")
        user = session.get(User, ticket.user_id, with_for_update=True)
        if not user or not mfa.two_factor_enabled(user):
            raise HTTPException(401, "This sign-in step expired. Sign in again.")
        rate_limit("mfa-user:" + user.id, request)
        if mfa.locked(user):
            raise HTTPException(429, LOCKED)
        method = mfa.verify_second_factor(user, body.code)
        if method:
            mfa.record_success(user)
            session.delete(ticket)
            audit(session, None, user.email, "account.login", client=client_address(request), secondStep=method)
            return session_response(request, response, session, user)
        # Commit the failure count (and, at the limit, the lock and the deleted ticket) before refusing.
        now_locked = mfa.record_failure(session, user)
        if now_locked:
            audit(session, None, user.email, "account.two_factor.locked", client=client_address(request))
    if now_locked:
        raise HTTPException(429, LOCKED)
    raise HTTPException(401, "That code is not valid. Try a current code or a recovery code.")


@router.post("/auth/totp/setup")
def totp_setup(request: Request):
    with request.app.state.db.begin() as session:
        user = account(request, session)["user"]
        if mfa.two_factor_enabled(user):
            raise CmsError("Two-step sign-in is already on. Turn it off first to use a new authenticator.", "CONFLICT")
        user.totp_pending = mfa.new_totp_secret()
        return {"secret": user.totp_pending, "uri": mfa.provisioning_uri(user.totp_pending, user.email)}


@router.post("/auth/totp/enable")
def totp_enable(body: Enable, request: Request):
    rate_limit("totp:" + client_address(request), request)
    with request.app.state.db.begin() as session:
        c = account(request, session)
        user = c["user"]
        if mfa.two_factor_enabled(user):
            raise CmsError("Two-step sign-in is already on.", "CONFLICT")
        if not user.totp_pending:
            raise CmsError("Start the authenticator setup again.")
        step = mfa.match_totp(user.totp_pending, body.code)
        if step is None:
            raise CmsError("That code does not match. Check the time on your phone and try the newest code.")
        # A stolen session alone must not be able to put its own authenticator on the account.
        error = None
        if mfa.has_password(user):
            _, error = step_up(session, user, password=body.password)
        if not error:
            codes, digests = mfa.new_recovery_codes()
            user.totp_secret, user.totp_pending, user.totp_last_step = user.totp_pending, None, step
            user.recovery_codes = digests
            # End every other session of this account; the one that turned it on stays signed in.
            session.execute(
                delete(Token).where(Token.kind == "session", Token.user_id == user.id, Token.id != c["token"].id)
            )
            audit(session, None, user.email, "account.two_factor.enable", client=client_address(request))
            return {"recoveryCodes": codes}
    raise error


@router.post("/auth/totp/disable")
def totp_disable(body: Code, request: Request):
    rate_limit("totp:" + client_address(request), request)
    with request.app.state.db.begin() as session:
        user = account(request, session)["user"]
        if not mfa.two_factor_enabled(user):
            raise CmsError("Two-step sign-in is already off.", "CONFLICT")
        _, error = step_up(session, user, code=body.code)
        if not error:
            mfa.disable(user)
            audit(session, None, user.email, "account.two_factor.disable", client=client_address(request))
            return {"ok": True}
    raise error


@router.post("/auth/totp/recovery-codes")
def recovery_codes(body: Code, request: Request):
    rate_limit("totp:" + client_address(request), request)
    with request.app.state.db.begin() as session:
        user = account(request, session)["user"]
        if not mfa.two_factor_enabled(user):
            raise CmsError("Turn on two-step sign-in first.")
        _, error = step_up(session, user, code=body.code)
        if not error:
            codes, digests = mfa.new_recovery_codes()
            user.recovery_codes = digests
            audit(session, None, user.email, "account.recovery_codes.replace", client=client_address(request))
            return {"recoveryCodes": codes}
    raise error


def new_challenge(session, purpose, user_id=None, scopes=()):
    challenge = b64url_encode(secrets.token_bytes(32))
    session.add(
        Token(
            id=digest(challenge),
            kind=CHALLENGE_KIND,
            name=purpose,
            user_id=user_id,
            scopes=list(scopes),
            expires_at=now() + timedelta(minutes=CHALLENGE_MINUTES),
        )
    )
    return challenge


def take_challenge(session, challenge, purpose):
    token = session.scalar(select(Token).where(Token.id == digest(challenge)).with_for_update())
    if not token or token.kind != CHALLENGE_KIND or token.name != purpose or token.expires_at <= now():
        raise WebAuthnError("This passkey request expired. Try again.")
    session.delete(token)
    return token


def passkey_error(error: WebAuthnError):
    return CmsError(str(error))


@router.post("/auth/passkeys/options")
def registration_options(request: Request, body: StepUp | None = None):
    """A passkey signs in without the code step, so adding one needs the account's strongest factor again.

    The proof is checked here and recorded on the single-use challenge; adding the passkey refuses
    a challenge that does not carry it.
    """
    settings = request.app.state.settings
    body = body or StepUp()
    rate_limit("totp:" + client_address(request), request)
    with request.app.state.db.begin() as session:
        user = account(request, session)["user"]
        rp_id, _ = relying_party(settings.public_url, settings.origins)
        existing = session.scalars(select(Passkey.id).where(Passkey.user_id == user.id)).all()
        if len(existing) >= MAX_PASSKEYS:
            raise CmsError(f"You can keep up to {MAX_PASSKEYS} passkeys. Remove one first.")
        if not mfa.two_factor_enabled(user) and not mfa.has_password(user):
            raise CmsError("Turn on two-step sign-in before adding a passkey.")
        method, error = step_up(session, user, code=body.code, password=body.password)
        if not error:
            return {
                "challenge": new_challenge(session, "register", user.id, [STEP_UP_SCOPE + str(method)]),
                "rp": {"id": rp_id, "name": "MossCMS"},
                "user": {"id": b64url_encode(user.id.encode()), "name": user.email, "displayName": user.name},
                "pubKeyCredParams": [{"type": "public-key", "alg": alg} for alg in SUPPORTED_ALGORITHMS],
                "timeout": CHALLENGE_MINUTES * 60 * 1000,
                "attestation": "none",
                "authenticatorSelection": {"residentKey": "required", "userVerification": "required"},
                "excludeCredentials": [{"type": "public-key", "id": key} for key in existing],
            }
    raise error


@router.post("/auth/passkeys")
def register_passkey(body: Registration, request: Request):
    settings = request.app.state.settings
    rate_limit("passkey:" + client_address(request), request)
    with request.app.state.db.begin() as session:
        user = account(request, session)["user"]
        rp_id, origins = relying_party(settings.public_url, settings.origins)
        try:
            challenge, _ = client_data(body.response.client_data_json, "webauthn.create", origins)
            token = take_challenge(session, challenge, "register")
            if token.user_id != user.id:
                raise WebAuthnError("This passkey request belongs to another account.")
            proof = next((scope for scope in token.scopes or [] if scope.startswith(STEP_UP_SCOPE)), None)
            if not proof:
                raise WebAuthnError("Confirm it is you before adding a passkey, then try again.")
            credential_id, public_key, algorithm, sign_count = verify_registration(
                body.response.attestation_object, rp_id
            )
        except WebAuthnError as error:
            raise passkey_error(error) from error
        if session.get(Passkey, credential_id):
            raise CmsError("This passkey is already registered.", "CONFLICT")
        key = Passkey(
            id=credential_id,
            user_id=user.id,
            name=body.name.strip() or "Passkey",
            public_key=public_key,
            algorithm=algorithm,
            sign_count=sign_count,
        )
        session.add(key)
        audit(
            session,
            None,
            user.email,
            "account.passkey.add",
            client=client_address(request),
            stepUp=proof.removeprefix(STEP_UP_SCOPE),
        )
        session.flush()
        return security_summary(session, user)


@router.delete("/auth/passkeys/{passkey_id}")
def remove_passkey(passkey_id: str, request: Request):
    with request.app.state.db.begin() as session:
        user = account(request, session)["user"]
        key = session.get(Passkey, passkey_id)
        if not key or key.user_id != user.id:
            raise CmsError("Passkey not found.", "NOT_FOUND")
        session.delete(key)
        audit(session, None, user.email, "account.passkey.remove", client=client_address(request))
        session.flush()
        return security_summary(session, user)


@router.post("/auth/passkey/options")
def sign_in_options(request: Request):
    settings = request.app.state.settings
    rate_limit("passkey:" + client_address(request), request)
    with request.app.state.db.begin() as session:
        rp_id, _ = relying_party(settings.public_url, settings.origins)
        return {
            "challenge": new_challenge(session, "login"),
            "rpId": rp_id,
            "timeout": CHALLENGE_MINUTES * 60 * 1000,
            "userVerification": "required",
            "allowCredentials": [],
        }


@router.post("/auth/passkey/login")
def passkey_login(body: Assertion, request: Request, response: Response):
    settings = request.app.state.settings
    rate_limit("passkey:" + client_address(request), request)
    failure = "This passkey could not sign you in. Use your password or another passkey."
    with request.app.state.db.begin() as session:
        rp_id, origins = relying_party(settings.public_url, settings.origins)
        try:
            challenge, raw = client_data(body.response.client_data_json, "webauthn.get", origins)
            take_challenge(session, challenge, "login")
        except WebAuthnError as error:
            raise HTTPException(401, str(error)) from error
        key = session.scalar(select(Passkey).where(Passkey.id == body.id).with_for_update())
        user = session.get(User, key.user_id) if key else None
        if not key or not user:
            raise HTTPException(401, failure)
        if body.response.user_handle and not hmac.compare_digest(
            body.response.user_handle, b64url_encode(user.id.encode())
        ):
            raise HTTPException(401, failure)
        try:
            key.sign_count = verify_assertion(
                body.response.authenticator_data,
                raw,
                body.response.signature,
                rp_id,
                key.public_key,
                key.algorithm,
                key.sign_count,
            )
        except WebAuthnError as error:
            raise HTTPException(401, str(error)) from error
        key.last_used_at = now()
        audit(session, None, user.email, "account.login", client=client_address(request), passkey=key.name)
        return session_response(request, response, session, user)
