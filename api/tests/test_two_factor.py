"""Two-step sign-in, recovery codes, and passkeys.

An account with two-step sign-in gets no session from its password alone: the login
returns a short-lived ticket, and only a current authenticator code or an unused
recovery code turns it into a session. Codes cannot be replayed. Passkeys are checked
with a simulated authenticator: the challenge is single use, the origin and site must
match, the device must verify the user, and a sign count that goes backwards is refused.
"""

import base64
import hashlib
import json
import struct
import sys
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs
from unittest.mock import MagicMock

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import cli, mfa
from app.security import digest, issue_token
from app.models import Audit, Passkey, Token, User, now
from test_oauth import AUTH_CODE, _register_github, _state_from, _transport

PASSWORD = "secure-test-password"
ORIGIN = "http://localhost:8001"
STEP = 60_000_000


@pytest.fixture
def fixed_time(monkeypatch):
    clock = {"step": STEP}
    monkeypatch.setattr(mfa, "current_step", lambda at=None: clock["step"])
    return clock


def code_for(secret, step):
    return mfa.totp_code(secret, step)


def turn_on(client, admin, clock):
    setup = client.post("/auth/totp/setup", headers=admin)
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]
    assert setup.json()["uri"].startswith("otpauth://totp/MossCMS%3Aadmin%40example.com?secret=" + secret)
    enabled = client.post(
        "/auth/totp/enable", headers=admin, json={"code": code_for(secret, clock["step"]), "password": PASSWORD}
    )
    assert enabled.status_code == 200, enabled.text
    codes = enabled.json()["recoveryCodes"]
    assert len(codes) == mfa.RECOVERY_CODE_COUNT and len(set(codes)) == len(codes)
    return secret, codes


def password_login(http):
    return http.post("/auth/login", json={"email": "admin@example.com", "password": PASSWORD})


def stored_user(app):
    with app.state.db() as session:
        user = session.scalar(select(User).where(User.email == "admin@example.com"))
        session.expunge(user)
        return user


def restart(app):
    """What a process restart forgets: the in-memory per-address and per-account limits."""
    app.state.login_attempts.clear()


def test_totp_matches_rfc_6238_vectors():
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert mfa.totp_code(secret, 59 // 30) == "287082"
    assert mfa.totp_code(secret, 1111111109 // 30) == "081804"
    assert mfa.match_totp(secret, "287 082", at=59) == 1
    assert mfa.match_totp(secret, "287082", last_step=1, at=59) is None


def test_password_alone_does_not_sign_in_when_two_step_is_on(client, admin, app, fixed_time):
    secret, _ = turn_on(client, admin, fixed_time)
    other = TestClient(app)
    first = password_login(other)
    assert first.status_code == 200
    body = first.json()
    assert set(body) == {"mfa"} and body["mfa"]["ticket"]
    assert "moss_session" not in first.headers.get("set-cookie", "")
    assert other.get("/auth/me").status_code == 401

    ticket = body["mfa"]["ticket"]
    assert other.post("/auth/login/mfa", json={"ticket": ticket, "code": "000000"}).status_code == 401
    # The code used to turn the feature on cannot be replayed.
    replay = other.post("/auth/login/mfa", json={"ticket": ticket, "code": code_for(secret, STEP)})
    assert replay.status_code == 401
    fixed_time["step"] += 1
    signed_in = other.post("/auth/login/mfa", json={"ticket": ticket, "code": code_for(secret, STEP + 1)})
    assert signed_in.status_code == 200, signed_in.text
    assert other.get("/auth/me").json()["user"]["email"] == "admin@example.com"
    # The ticket is single use.
    again = other.post("/auth/login/mfa", json={"ticket": ticket, "code": code_for(secret, STEP + 1)})
    assert again.status_code == 401
    with app.state.db() as session:
        actions = session.scalars(select(Audit.action).where(Audit.actor == "admin@example.com")).all()
        assert "account.two_factor.enable" in actions and "account.login.password" in actions


def test_expired_ticket_is_refused(client, admin, app, fixed_time):
    secret, _ = turn_on(client, admin, fixed_time)
    ticket = password_login(TestClient(app)).json()["mfa"]["ticket"]
    with app.state.db.begin() as session:
        row = session.get(Token, mfa.digest(ticket))
        row.expires_at = now() - timedelta(seconds=1)
    fixed_time["step"] += 1
    response = TestClient(app).post("/auth/login/mfa", json={"ticket": ticket, "code": code_for(secret, STEP + 1)})
    assert response.status_code == 401


def test_recovery_codes_work_once_and_can_be_replaced(client, admin, app, fixed_time):
    secret, codes = turn_on(client, admin, fixed_time)
    other = TestClient(app)
    ticket = password_login(other).json()["mfa"]["ticket"]
    assert other.post("/auth/login/mfa", json={"ticket": ticket, "code": codes[0].upper()}).status_code == 200
    assert other.get("/auth/security").json()["recoveryCodesLeft"] == mfa.RECOVERY_CODE_COUNT - 1
    third = TestClient(app)
    ticket = password_login(third).json()["mfa"]["ticket"]
    assert third.post("/auth/login/mfa", json={"ticket": ticket, "code": codes[0]}).status_code == 401

    assert client.post("/auth/totp/recovery-codes", headers=admin, json={"code": "nope"}).status_code == 422
    replaced = client.post("/auth/totp/recovery-codes", headers=admin, json={"code": codes[1]})
    assert replaced.status_code == 200
    assert codes[2] not in replaced.json()["recoveryCodes"]
    with app.state.db() as session:
        stored = session.scalar(select(User).where(User.email == "admin@example.com")).recovery_codes
        assert codes[2] not in json.dumps(stored) and replaced.json()["recoveryCodes"][0] not in json.dumps(stored)


def test_turning_off_needs_a_code_and_csrf(client, admin, app, fixed_time):
    secret, _ = turn_on(client, admin, fixed_time)
    no_csrf = {k: v for k, v in admin.items() if k != "x-moss-csrf"}
    fixed_time["step"] += 1
    code = code_for(secret, STEP + 1)
    assert client.post("/auth/totp/disable", headers=no_csrf, json={"code": code}).status_code == 403
    assert client.post("/auth/totp/disable", headers=admin, json={"code": "123456"}).status_code == 422
    assert client.post("/auth/totp/disable", headers=admin, json={"code": code}).status_code == 200
    assert client.get("/auth/security").json()["twoFactor"] is False
    response = password_login(TestClient(app))
    assert response.status_code == 200 and "csrf" in response.json()


def test_setup_needs_a_signed_in_account(app):
    anonymous = TestClient(app)
    assert anonymous.post("/auth/totp/setup").status_code == 401
    assert anonymous.get("/auth/security").status_code == 401
    assert anonymous.post("/auth/passkeys/options").status_code == 401


def test_recovery_link_still_asks_for_the_second_step(client, admin, app, fixed_time):
    turn_on(client, admin, fixed_time)
    with app.state.db.begin() as session:
        user = session.scalar(select(User).where(User.email == "admin@example.com"))
        raw, _ = issue_token(session, "reset", days=1, user_id=user.id, email=user.email)
    owner = TestClient(app)
    accepted = owner.post(
        "/auth/accept",
        json={"token": raw, "email": "admin@example.com", "password": "replacement-password", "name": "Admin"},
    )
    assert accepted.status_code == 200
    assert set(accepted.json()) == {"mfa"}
    assert owner.get("/auth/me").status_code == 401


def test_operator_can_turn_off_two_step_for_a_lost_phone(client, admin, app, fixed_time, monkeypatch, capsys):
    turn_on(client, admin, fixed_time)
    monkeypatch.setattr(cli, "load_dotenv", lambda: None)
    monkeypatch.setattr(
        cli,
        "Settings",
        lambda: SimpleNamespace(validate=lambda: SimpleNamespace(database_url="test", public_url=ORIGIN)),
    )
    monkeypatch.setattr(cli, "database", lambda url: (MagicMock(), app.state.db))
    monkeypatch.setattr(sys, "argv", ["moss", "reset-two-factor", "--email", "Admin@example.com"])
    cli.main()
    assert "Two-step sign-in is off" in capsys.readouterr().out
    response = password_login(TestClient(app))
    assert response.status_code == 200 and "csrf" in response.json()


# --- passkeys -----------------------------------------------------------------------------


def b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def cbor(value) -> bytes:
    def head(major, argument):
        if argument < 24:
            return bytes([major << 5 | argument])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if argument < 1 << (8 * size):
                return bytes([major << 5 | info]) + argument.to_bytes(size, "big")
        raise ValueError(argument)

    if isinstance(value, bool):
        return bytes([0xF5 if value else 0xF4])
    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        return head(3, len(value.encode())) + value.encode()
    if isinstance(value, dict):
        return head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())
    raise TypeError(value)


class Authenticator:
    def __init__(self, rp_id="localhost", flags=0x05):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = b"credential-" + bytes(range(16))
        self.rp_id = rp_id
        self.flags = flags
        self.count = 0

    def auth_data(self, attested=False):
        flags = self.flags | (0x40 if attested else 0)
        data = hashlib.sha256(self.rp_id.encode()).digest() + bytes([flags]) + struct.pack(">I", self.count)
        if attested:
            numbers = self.key.public_key().public_numbers()
            cose = {1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")}
            data += bytes(16) + struct.pack(">H", len(self.credential_id)) + self.credential_id + cbor(cose)
        return data

    @staticmethod
    def client_data(kind, challenge, origin=ORIGIN):
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin}).encode()

    def create(self, options, origin=ORIGIN):
        attestation = cbor({"fmt": "none", "attStmt": {}, "authData": self.auth_data(attested=True)})
        return {
            "name": "Laptop",
            "response": {
                "clientDataJSON": b64(self.client_data("webauthn.create", options["challenge"], origin)),
                "attestationObject": b64(attestation),
            },
        }

    def get(self, options, user_handle, origin=ORIGIN, count_step=1):
        self.count += count_step
        data = self.auth_data()
        client = self.client_data("webauthn.get", options["challenge"], origin)
        signature = self.key.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {
            "id": b64(self.credential_id),
            "response": {
                "clientDataJSON": b64(client),
                "authenticatorData": b64(data),
                "signature": b64(signature),
                "userHandle": user_handle,
            },
        }


def register(client, admin, device, origin=ORIGIN, proof=None):
    options = client.post("/auth/passkeys/options", headers=admin, json=proof or {"password": PASSWORD})
    assert options.status_code == 200, options.text
    body = options.json()
    assert body["rp"]["id"] == "localhost" and body["authenticatorSelection"]["userVerification"] == "required"
    return body, client.post("/auth/passkeys", headers=admin, json=device.create(body, origin))


def test_passkey_registers_and_signs_in_without_a_password(client, admin, app):
    device = Authenticator()
    options, added = register(client, admin, device)
    assert added.status_code == 200, added.text
    assert [key["name"] for key in added.json()["passkeys"]] == ["Laptop"]
    # The registration challenge was single use.
    assert client.post("/auth/passkeys", headers=admin, json=device.create(options)).status_code == 422

    visitor = TestClient(app)
    sign_in = visitor.post("/auth/passkey/options").json()
    response = visitor.post("/auth/passkey/login", json=device.get(sign_in, options["user"]["id"]))
    assert response.status_code == 200, response.text
    assert visitor.get("/auth/me").json()["user"]["email"] == "admin@example.com"
    # The sign-in challenge was single use too.
    assert visitor.post("/auth/passkey/login", json=device.get(sign_in, options["user"]["id"])).status_code == 401


def test_passkey_sign_in_skips_the_code_step(client, admin, app, fixed_time):
    secret, _ = turn_on(client, admin, fixed_time)
    device = Authenticator()
    fixed_time["step"] += 1
    options, added = register(client, admin, device, proof={"code": code_for(secret, STEP + 1)})
    assert added.status_code == 200
    visitor = TestClient(app)
    sign_in = visitor.post("/auth/passkey/options").json()
    response = visitor.post("/auth/passkey/login", json=device.get(sign_in, options["user"]["id"]))
    assert response.status_code == 200 and "csrf" in response.json()


def test_passkey_from_another_site_or_without_user_verification_is_refused(client, admin, app):
    _, wrong_origin = register(client, admin, Authenticator(), origin="https://evil.example")
    assert wrong_origin.status_code == 422
    _, wrong_site = register(client, admin, Authenticator(rp_id="evil.example"))
    assert wrong_site.status_code == 422
    _, no_verification = register(client, admin, Authenticator(flags=0x01))
    assert no_verification.status_code == 422
    assert client.get("/auth/security").json()["passkeys"] == []


def test_passkey_sign_count_going_backwards_is_refused(client, admin, app):
    device = Authenticator()
    options, _ = register(client, admin, device)
    visitor = TestClient(app)
    handle = options["user"]["id"]
    first = visitor.post("/auth/passkey/login", json=device.get(visitor.post("/auth/passkey/options").json(), handle))
    assert first.status_code == 200
    device.count -= 1
    cloned = visitor.post(
        "/auth/passkey/login", json=device.get(visitor.post("/auth/passkey/options").json(), handle, count_step=0)
    )
    assert cloned.status_code == 401


def test_passkey_with_a_bad_signature_or_another_user_handle_is_refused(client, admin, app):
    device = Authenticator()
    options, _ = register(client, admin, device)
    visitor = TestClient(app)
    wrong_handle = device.get(visitor.post("/auth/passkey/options").json(), b64(b"someone-else"))
    assert visitor.post("/auth/passkey/login", json=wrong_handle).status_code == 401
    forged = device.get(visitor.post("/auth/passkey/options").json(), options["user"]["id"])
    forged["response"]["signature"] = b64(b"\x30\x06\x02\x01\x01\x02\x01\x01")
    assert visitor.post("/auth/passkey/login", json=forged).status_code == 401
    assert visitor.get("/auth/me").status_code == 401


def test_passkey_can_be_removed_only_by_its_owner(client, admin, app):
    device = Authenticator()
    _, added = register(client, admin, device)
    key_id = added.json()["passkeys"][0]["id"]
    assert client.delete(f"/auth/passkeys/{key_id}", headers=admin).status_code == 200
    assert client.get("/auth/security").json()["passkeys"] == []
    assert client.delete(f"/auth/passkeys/{key_id}", headers=admin).status_code == 404


# --- step-up before adding a passkey --------------------------------------------------------


def test_adding_a_passkey_needs_the_password_when_two_step_is_off(client, admin, app):
    assert client.post("/auth/passkeys/options", headers=admin).status_code == 422
    assert client.post("/auth/passkeys/options", headers=admin, json={}).status_code == 422
    wrong = client.post("/auth/passkeys/options", headers=admin, json={"password": "not-the-password"})
    assert wrong.status_code == 422 and "password" in wrong.json()["detail"]
    # A code is not accepted in place of the password while two-step sign-in is off.
    assert client.post("/auth/passkeys/options", headers=admin, json={"code": "123456"}).status_code == 422
    assert stored_user(app).mfa_failures == 4
    _, added = register(client, admin, Authenticator())
    assert added.status_code == 200, added.text
    assert stored_user(app).mfa_failures == 0
    with app.state.db() as session:
        added_audit = session.scalar(select(Audit).where(Audit.action == "account.passkey.add"))
        assert added_audit.details["stepUp"] == "password"


def test_adding_a_passkey_needs_a_code_when_two_step_is_on(client, admin, app, fixed_time):
    secret, codes = turn_on(client, admin, fixed_time)
    fixed_time["step"] += 1
    # The password is not enough once two-step sign-in is on, and neither is a replayed code.
    no_code = client.post("/auth/passkeys/options", headers=admin, json={"password": PASSWORD})
    assert no_code.status_code == 422
    replayed = client.post("/auth/passkeys/options", headers=admin, json={"code": code_for(secret, STEP)})
    assert replayed.status_code == 422
    _, with_totp = register(client, admin, Authenticator(), proof={"code": code_for(secret, STEP + 1)})
    assert with_totp.status_code == 200, with_totp.text

    restart(app)
    second = Authenticator()
    second.credential_id = b"credential-two-" + bytes(range(16))
    _, with_recovery = register(client, admin, second, proof={"code": codes[0]})
    assert with_recovery.status_code == 200, with_recovery.text
    assert len(with_recovery.json()["passkeys"]) == 2
    # The recovery code was used up by the step-up.
    assert with_recovery.json()["recoveryCodesLeft"] == mfa.RECOVERY_CODE_COUNT - 1
    assert client.post("/auth/passkeys/options", headers=admin, json={"code": codes[0]}).status_code == 422


def test_a_passkey_cannot_be_added_with_a_challenge_that_skipped_the_step_up(client, admin, app):
    device = Authenticator()
    with app.state.db.begin() as session:
        user = session.scalar(select(User).where(User.email == "admin@example.com"))
        # A registration challenge made without the proof, e.g. by calling the add route directly.
        session.add(
            Token(
                id=digest("unproven-challenge"),
                kind="webauthn",
                name="register",
                user_id=user.id,
                expires_at=now() + timedelta(minutes=5),
            )
        )
    refused = client.post("/auth/passkeys", headers=admin, json=device.create({"challenge": "unproven-challenge"}))
    assert refused.status_code == 422 and "Confirm it is you" in refused.json()["detail"]
    invented = client.post("/auth/passkeys", headers=admin, json=device.create({"challenge": "never-issued"}))
    assert invented.status_code == 422
    with app.state.db() as session:
        assert session.scalars(select(Passkey)).all() == []


def test_provider_only_account_turns_on_two_step_before_adding_a_passkey(client, admin, app):
    with app.state.db.begin() as session:
        session.scalar(select(User).where(User.email == "admin@example.com")).password_hash = "oauth-only"
    assert client.get("/auth/security").json()["hasPassword"] is False
    response = client.post("/auth/passkeys/options", headers=admin, json={"password": "oauth-only"})
    assert response.status_code == 422 and "Turn on two-step sign-in" in response.json()["detail"]


def test_turning_on_two_step_needs_the_password_and_ends_other_sessions(client, admin, app, fixed_time):
    other = TestClient(app)
    assert password_login(other).status_code == 200
    assert other.get("/auth/me").status_code == 200
    secret = client.post("/auth/totp/setup", headers=admin).json()["secret"]
    code = code_for(secret, STEP)
    missing = client.post("/auth/totp/enable", headers=admin, json={"code": code})
    assert missing.status_code == 422
    wrong = client.post("/auth/totp/enable", headers=admin, json={"code": code, "password": "not-the-password"})
    assert wrong.status_code == 422
    assert client.get("/auth/security").json()["twoFactor"] is False
    enabled = client.post("/auth/totp/enable", headers=admin, json={"code": code, "password": PASSWORD})
    assert enabled.status_code == 200, enabled.text
    # The browser that turned it on stays signed in; every other session ends.
    assert client.get("/auth/me").status_code == 200
    assert other.get("/auth/me").status_code == 401


# --- failed codes are counted in the database -----------------------------------------------


def test_wrong_codes_lock_the_account_across_restarts_and_drop_the_ticket(client, admin, app, fixed_time):
    secret, _ = turn_on(client, admin, fixed_time)
    other = TestClient(app)
    ticket = password_login(other).json()["mfa"]["ticket"]
    for attempt in range(mfa.MAX_FAILURES - 1):
        wrong = other.post("/auth/login/mfa", json={"ticket": ticket, "code": "000000"})
        assert wrong.status_code == 401, attempt
    assert stored_user(app).mfa_failures == mfa.MAX_FAILURES - 1
    last = other.post("/auth/login/mfa", json={"ticket": ticket, "code": "000000"})
    assert last.status_code == 429
    with app.state.db() as session:
        assert session.get(Token, digest(ticket)) is None
    fixed_time["step"] += 1
    # The ticket is gone, even with a correct code.
    gone = other.post("/auth/login/mfa", json={"ticket": ticket, "code": code_for(secret, STEP + 1)})
    assert gone.status_code == 401

    restart(app)
    fresh = password_login(other).json()["mfa"]["ticket"]
    locked = other.post("/auth/login/mfa", json={"ticket": fresh, "code": code_for(secret, STEP + 1)})
    assert locked.status_code == 429
    assert stored_user(app).mfa_locked_until > now()
    with app.state.db() as session:
        assert "account.two_factor.locked" in session.scalars(select(Audit.action)).all()

    # Once the lock ends a correct code signs in and resets the count.
    with app.state.db.begin() as session:
        session.scalar(select(User).where(User.email == "admin@example.com")).mfa_locked_until = now() - timedelta(
            seconds=1
        )
    signed_in = other.post("/auth/login/mfa", json={"ticket": fresh, "code": code_for(secret, STEP + 1)})
    assert signed_in.status_code == 200, signed_in.text
    user = stored_user(app)
    assert user.mfa_failures == 0 and user.mfa_locked_until is None


def test_after_a_lock_each_further_wrong_code_locks_again(client, admin, app, fixed_time):
    turn_on(client, admin, fixed_time)
    with app.state.db.begin() as session:
        user = session.scalar(select(User).where(User.email == "admin@example.com"))
        user.mfa_failures, user.mfa_locked_until = mfa.MAX_FAILURES, now() - timedelta(seconds=1)
    other = TestClient(app)
    ticket = password_login(other).json()["mfa"]["ticket"]
    assert other.post("/auth/login/mfa", json={"ticket": ticket, "code": "000000"}).status_code == 429
    assert stored_user(app).mfa_locked_until > now()


def test_a_correct_code_resets_the_count(client, admin, app, fixed_time):
    secret, _ = turn_on(client, admin, fixed_time)
    other = TestClient(app)
    ticket = password_login(other).json()["mfa"]["ticket"]
    for _ in range(mfa.MAX_FAILURES - 1):
        assert other.post("/auth/login/mfa", json={"ticket": ticket, "code": "000000"}).status_code == 401
    fixed_time["step"] += 1
    assert other.post("/auth/login/mfa", json={"ticket": ticket, "code": code_for(secret, STEP + 1)}).status_code == 200
    assert stored_user(app).mfa_failures == 0
    restart(app)
    ticket = password_login(other).json()["mfa"]["ticket"]
    for _ in range(mfa.MAX_FAILURES - 1):
        assert other.post("/auth/login/mfa", json={"ticket": ticket, "code": "000000"}).status_code == 401
    assert stored_user(app).mfa_locked_until is None


def test_step_up_failures_share_the_count_with_the_code_step(client, admin, app, fixed_time):
    secret, _ = turn_on(client, admin, fixed_time)
    other = TestClient(app)
    ticket = password_login(other).json()["mfa"]["ticket"]
    for _ in range(mfa.MAX_FAILURES - 1):
        assert client.post("/auth/totp/disable", headers=admin, json={"code": "000000"}).status_code == 422
    restart(app)
    assert client.post("/auth/passkeys/options", headers=admin, json={"code": "000000"}).status_code == 429
    fixed_time["step"] += 1
    # Locked: neither the step-up nor the sign-in code step accepts a correct code now.
    assert (
        client.post("/auth/totp/disable", headers=admin, json={"code": code_for(secret, STEP + 1)}).status_code == 429
    )
    assert other.post("/auth/login/mfa", json={"ticket": ticket, "code": code_for(secret, STEP + 1)}).status_code == 401
    assert client.get("/auth/security").json()["twoFactor"] is True


def test_provider_sign_in_with_two_step_on_still_goes_through_the_ticket(client, admin, app, fixed_time):
    _register_github(app, _transport([]))
    link = client.post("/auth/oauth/github/link", headers=admin)
    linked = client.get(
        "/auth/oauth/github/callback",
        params={"code": AUTH_CODE, "state": _state_from(link.json()["url"])},
        follow_redirects=False,
    )
    assert linked.headers["location"] == "/#content"
    # Linking signed this browser in again, with a new CSRF token.
    admin = {**admin, "x-moss-csrf": client.get("/auth/me").json()["csrf"]}
    secret, _ = turn_on(client, admin, fixed_time)

    visitor = TestClient(app)
    start = visitor.get("/auth/oauth/github/start", follow_redirects=False)
    assert start.status_code == 302, start.text
    callback = visitor.get(
        "/auth/oauth/github/callback",
        params={"code": AUTH_CODE, "state": _state_from(start.headers["location"])},
        follow_redirects=False,
    )
    assert callback.status_code == 303
    location = callback.headers["location"]
    assert location.startswith("/#login?mfa=")
    assert "moss_session" not in callback.headers.get("set-cookie", "")
    assert visitor.get("/auth/me").status_code == 401
    ticket = parse_qs(location.split("?", 1)[1])["mfa"][0]
    assert visitor.post("/auth/login/mfa", json={"ticket": ticket, "code": "000000"}).status_code == 401
    assert stored_user(app).mfa_failures == 1
    fixed_time["step"] += 1
    signed_in = visitor.post("/auth/login/mfa", json={"ticket": ticket, "code": code_for(secret, STEP + 1)})
    assert signed_in.status_code == 200, signed_in.text
    assert visitor.get("/auth/me").json()["user"]["email"] == "admin@example.com"
