# Two-step sign-in and passkeys

Every account can add two protections in **Settings → Sign-in security**. Both work without a third-party service, a mail server, or a new dependency.

## Two-step sign-in (authenticator app)

1. Choose **Set up an authenticator app**. MossCMS shows a setup key and an `otpauth://` link. Open the link on your phone, or type the key into an authenticator app (Google Authenticator, 1Password, Authy, and others that support RFC 6238 time-based codes).
2. Enter the 6-digit code the app shows, and your password if the account has one. Two-step sign-in turns on only after a correct code. Turning it on signs the account out everywhere except the browser that turned it on.
3. Save the ten recovery codes that appear. Each one works once. They are shown only at this moment; the server keeps only their SHA-256 digests.

After that, a correct password, a password recovery link, or a GitHub/OIDC sign-in does not create a session by itself. The server returns a ticket that is valid for five minutes, and the session starts only after a current authenticator code or an unused recovery code is entered with it.

- Codes follow RFC 6238: SHA-1, 6 digits, 30-second steps, one step of clock drift either side.
- A code that was already accepted cannot be used again, even within its 30 seconds.
- Code checks are rate limited per client address and per account, like the password check.
- Wrong codes are also counted per account in the database. After five wrong codes in a row the code step is locked for 15 minutes and pending sign-in tickets are deleted, so the password has to be entered again. A correct code resets the count. While the count is at the limit, each further wrong code locks the step again.
- Turning two-step sign-in off, or replacing the recovery codes, needs a current code or a recovery code.
- Connecting a provider in **Settings** while already signed in does not ask for a code again.

The authenticator secret is stored in the `users` table so the server can check codes. Protect database backups as you already do, because they include account and session data.

### A lost phone

Use a recovery code at the code step, then set up the new phone. Without a recovery code, an operator on the server can turn two-step sign-in off for the account:

```sh
docker compose exec app python -m app.cli reset-two-factor --email person@example.com
```

The command is recorded in the audit log as `account.two_factor.reset`. It keeps the account's passkeys and password.

## Passkeys

A passkey signs you in with your fingerprint, face, or device PIN instead of a password. Add one with **Add a passkey** in **Settings**, then choose **Sign in with a passkey** on the sign-in page.

Because a passkey sign-in skips the code step, adding a passkey asks you to confirm it is you first: a current authenticator code or a recovery code when two-step sign-in is on, or your password when it is off. A signed-in browser alone cannot add one. Accounts made through a sign-in provider have no password, so they turn on two-step sign-in before adding a passkey. Wrong codes and passwords here count toward the same lock as the code step.

- The relying-party id is the host name of `MOSS_PUBLIC_URL`. Browser origins listed in `MOSS_ORIGINS` on the same host (or a subdomain of it) may also run the ceremony, so the Vite development server on `localhost:5173` works with the default `localhost:8001` public URL.
- Passkeys need HTTPS in production. Browsers allow `http://localhost` for development only.
- The server asks for user verification and refuses a response without it. A passkey sign-in therefore skips the code step: the device already checked something you have and something you know or are.
- Each challenge is random, single use, and expires after five minutes.
- Registration asks for attestation `none`, so the server stores only the credential id and its public key (ES256, EdDSA, or RS256). Signatures are verified with the `cryptography` package that the API already installs.
- A sign count that goes backwards is refused, because that can mean the key was copied.
- Changing `MOSS_PUBLIC_URL` to another host makes existing passkeys stop working. Add new ones after the move.

## Routes

All routes are under `/auth`, private, and listed in the [client hardening route table](client-hardening.md#private-admin-and-public-delivery).

| Route | Purpose |
| --- | --- |
| `POST /auth/login/mfa` | Finish a sign-in with `{ticket, code}` |
| `GET /auth/security` | Two-step status, recovery codes left, and passkeys for the signed-in account |
| `POST /auth/totp/setup`, `/enable`, `/disable`, `/recovery-codes` | Manage two-step sign-in (session and CSRF header required) |
| `POST /auth/passkeys/options`, `POST /auth/passkeys`, `DELETE /auth/passkeys/{id}` | Add or remove a passkey (session and CSRF header required; `options` also takes `{code}` or `{password}`) |
| `POST /auth/passkey/options`, `POST /auth/passkey/login` | Sign in with a passkey |
