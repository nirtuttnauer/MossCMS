"""Account security routes: two-step sign-in with an authenticator app, recovery codes, and passkeys."""

import hmac
import secrets
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from . import mfa
from .accounts import rate_limit, session_response
from .models import Passkey, Token, User, now
from .security import CmsError, audit, client_address, digest, identify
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


class Code(BaseModel):
    code: str = Field(min_length=1, max_length=40)


class SecondStep(Code):
    ticket: str = Field(min_length=1, max_length=256)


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


def confirmed(user, code):
    method = mfa.verify_second_factor(user, code)
    if not method:
        raise CmsError("That code is not valid. Use a current code from your authenticator app or a recovery code.")
    return method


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
        user = session.get(User, ticket.user_id)
        if not user or not mfa.two_factor_enabled(user):
            raise HTTPException(401, "This sign-in step expired. Sign in again.")
        rate_limit("mfa-user:" + user.id, request)
        method = mfa.verify_second_factor(user, body.code)
        if not method:
            raise HTTPException(401, "That code is not valid. Try a current code or a recovery code.")
        session.delete(ticket)
        audit(session, None, user.email, "account.login", client=client_address(request), secondStep=method)
        return session_response(request, response, session, user)


@router.post("/auth/totp/setup")
def totp_setup(request: Request):
    with request.app.state.db.begin() as session:
        user = account(request, session)["user"]
        if mfa.two_factor_enabled(user):
            raise CmsError("Two-step sign-in is already on. Turn it off first to use a new authenticator.", "CONFLICT")
        user.totp_pending = mfa.new_totp_secret()
        return {"secret": user.totp_pending, "uri": mfa.provisioning_uri(user.totp_pending, user.email)}


@router.post("/auth/totp/enable")
def totp_enable(body: Code, request: Request):
    rate_limit("totp:" + client_address(request), request)
    with request.app.state.db.begin() as session:
        user = account(request, session)["user"]
        if mfa.two_factor_enabled(user):
            raise CmsError("Two-step sign-in is already on.", "CONFLICT")
        if not user.totp_pending:
            raise CmsError("Start the authenticator setup again.")
        step = mfa.match_totp(user.totp_pending, body.code)
        if step is None:
            raise CmsError("That code does not match. Check the time on your phone and try the newest code.")
        codes, digests = mfa.new_recovery_codes()
        user.totp_secret, user.totp_pending, user.totp_last_step = user.totp_pending, None, step
        user.recovery_codes = digests
        audit(session, None, user.email, "account.two_factor.enable", client=client_address(request))
        return {"recoveryCodes": codes}


@router.post("/auth/totp/disable")
def totp_disable(body: Code, request: Request):
    rate_limit("totp:" + client_address(request), request)
    with request.app.state.db.begin() as session:
        user = account(request, session)["user"]
        if not mfa.two_factor_enabled(user):
            raise CmsError("Two-step sign-in is already off.", "CONFLICT")
        confirmed(user, body.code)
        mfa.disable(user)
        audit(session, None, user.email, "account.two_factor.disable", client=client_address(request))
        return {"ok": True}


@router.post("/auth/totp/recovery-codes")
def recovery_codes(body: Code, request: Request):
    rate_limit("totp:" + client_address(request), request)
    with request.app.state.db.begin() as session:
        user = account(request, session)["user"]
        if not mfa.two_factor_enabled(user):
            raise CmsError("Turn on two-step sign-in first.")
        confirmed(user, body.code)
        codes, digests = mfa.new_recovery_codes()
        user.recovery_codes = digests
        audit(session, None, user.email, "account.recovery_codes.replace", client=client_address(request))
        return {"recoveryCodes": codes}


def new_challenge(session, purpose, user_id=None):
    challenge = b64url_encode(secrets.token_bytes(32))
    session.add(
        Token(
            id=digest(challenge),
            kind=CHALLENGE_KIND,
            name=purpose,
            user_id=user_id,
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
def registration_options(request: Request):
    settings = request.app.state.settings
    with request.app.state.db.begin() as session:
        user = account(request, session)["user"]
        rp_id, _ = relying_party(settings.public_url, settings.origins)
        existing = session.scalars(select(Passkey.id).where(Passkey.user_id == user.id)).all()
        if len(existing) >= MAX_PASSKEYS:
            raise CmsError(f"You can keep up to {MAX_PASSKEYS} passkeys. Remove one first.")
        return {
            "challenge": new_challenge(session, "register", user.id),
            "rp": {"id": rp_id, "name": "MossCMS"},
            "user": {"id": b64url_encode(user.id.encode()), "name": user.email, "displayName": user.name},
            "pubKeyCredParams": [{"type": "public-key", "alg": alg} for alg in SUPPORTED_ALGORITHMS],
            "timeout": CHALLENGE_MINUTES * 60 * 1000,
            "attestation": "none",
            "authenticatorSelection": {"residentKey": "required", "userVerification": "required"},
            "excludeCredentials": [{"type": "public-key", "id": key} for key in existing],
        }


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
        audit(session, None, user.email, "account.passkey.add", client=client_address(request))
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
