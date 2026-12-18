import { rest } from './api'

export type Passkey = { id: string; name: string; createdAt: string; lastUsedAt: string | null }
export type AccountSecurity = { twoFactor: boolean; hasPassword: boolean; recoveryCodesLeft: number; passkeys: Passkey[] }
/** Proof that the account holder is present: a code when two-step sign-in is on, else the password. */
export type StepUp = { code: string } | { password: string }
export type SignInResult = { mfa?: { ticket: string } }

type RegistrationOptions = {
  challenge: string
  rp: { id: string; name: string }
  user: { id: string; name: string; displayName: string }
  pubKeyCredParams: { type: 'public-key'; alg: number }[]
  timeout: number
  attestation: AttestationConveyancePreference
  authenticatorSelection: AuthenticatorSelectionCriteria
  excludeCredentials: { type: 'public-key'; id: string }[]
}
type SignInOptions = { challenge: string; rpId: string; timeout: number; userVerification: UserVerificationRequirement }

export function fromBase64Url(value: string) {
  const base64 = value.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (value.length % 4)) % 4)
  return Uint8Array.from(atob(base64), character => character.charCodeAt(0))
}

export function toBase64Url(buffer: ArrayBuffer) {
  let binary = ''
  for (const byte of new Uint8Array(buffer)) binary += String.fromCharCode(byte)
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

export function passkeysSupported() {
  return typeof window !== 'undefined' && 'PublicKeyCredential' in window && Boolean(navigator.credentials)
}

export function passkeyMessage(error: unknown, fallback: (error: unknown) => string) {
  if (error instanceof DOMException && error.name === 'NotAllowedError') return 'The passkey request was cancelled or timed out.'
  if (error instanceof DOMException && error.name === 'InvalidStateError') return 'This device already has a passkey for your account.'
  return fallback(error)
}

export async function addPasskey(name: string, proof: StepUp) {
  const options = await rest<RegistrationOptions>('/auth/passkeys/options', 'POST', proof)
  const credential = await navigator.credentials.create({
    publicKey: {
      challenge: fromBase64Url(options.challenge),
      rp: options.rp,
      user: { id: fromBase64Url(options.user.id), name: options.user.name, displayName: options.user.displayName },
      pubKeyCredParams: options.pubKeyCredParams,
      timeout: options.timeout,
      attestation: options.attestation,
      authenticatorSelection: options.authenticatorSelection,
      excludeCredentials: options.excludeCredentials.map(credential => ({ type: credential.type, id: fromBase64Url(credential.id) })),
    },
  }) as PublicKeyCredential | null
  if (!credential) throw new Error('The passkey request was cancelled.')
  const response = credential.response as AuthenticatorAttestationResponse
  return rest<AccountSecurity>('/auth/passkeys', 'POST', {
    name,
    response: { clientDataJSON: toBase64Url(response.clientDataJSON), attestationObject: toBase64Url(response.attestationObject) },
  })
}

export async function signInWithPasskey() {
  const options = await rest<SignInOptions>('/auth/passkey/options', 'POST')
  const credential = await navigator.credentials.get({
    publicKey: { challenge: fromBase64Url(options.challenge), rpId: options.rpId, timeout: options.timeout, userVerification: options.userVerification },
  }) as PublicKeyCredential | null
  if (!credential) throw new Error('The passkey request was cancelled.')
  const response = credential.response as AuthenticatorAssertionResponse
  return rest<unknown>('/auth/passkey/login', 'POST', {
    id: credential.id,
    response: {
      clientDataJSON: toBase64Url(response.clientDataJSON),
      authenticatorData: toBase64Url(response.authenticatorData),
      signature: toBase64Url(response.signature),
      userHandle: response.userHandle ? toBase64Url(response.userHandle) : null,
    },
  })
}
