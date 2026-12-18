import { useState, type FormEvent } from 'react'
import { ArrowRight, LockKeyhole } from 'lucide-react'
import { Button } from '../components/ui/button'
import { ApiError, message, rest, type Me, type Provider } from '../lib/api'
import { passkeyMessage, passkeysSupported, signInWithPasskey, type SignInResult } from '../lib/passkeys'

export function Auth({ initialized, providers, onSuccess, me }: { initialized: boolean; providers: Provider[]; onSuccess: () => void; me: Me | null }) {
  const hash = location.hash.slice(1)
  const invite = hash.startsWith('invite/')
  const reset = hash.startsWith('reset/')
  const token = invite || reset ? hash.split('/')[1] : ''
  const [error, setError] = useState(new URLSearchParams(hash.split('?')[1]).get('error') || '')
  const [ticket, setTicket] = useState(new URLSearchParams(hash.split('?')[1]).get('mfa') || '')
  const [busy, setBusy] = useState(false)
  const [signingIn, setSigningIn] = useState(false)
  const title = !initialized ? 'Create your workspace' : reset ? 'Reset your password' : invite && !signingIn ? 'Join your team' : 'Welcome back'
  const login = initialized && !reset && !(invite && !signingIn)
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true); setError('')
    const formElement = event.currentTarget
    try {
      const form = Object.fromEntries(new FormData(formElement))
      const path = !initialized ? '/auth/setup' : (invite && !signingIn) || reset ? '/auth/accept' : '/auth/login'
      const result = await rest<SignInResult>(path, 'POST', { ...form, token: token || form.token, name: form.name || me?.user.name || 'Member', password: form.password || 'existing-account' })
      if (result?.mfa) { setTicket(result.mfa.ticket); return }
      finish()
    } catch (reason) { setError(login && reason instanceof ApiError && reason.message === 'Invalid email or password.' ? reason.message : message(reason)) }
    finally { setBusy(false) }
  }
  function finish() {
    setTicket('')
    if (invite && signingIn) setSigningIn(false)
    else if (!['content', 'overview', 'publications', 'types', 'assets', 'team', 'explorer', 'settings'].includes(hash.split('?')[0])) location.hash = 'content'
    onSuccess()
  }
  async function verify(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true); setError('')
    try {
      await rest('/auth/login/mfa', 'POST', { ticket, code: new FormData(event.currentTarget).get('code') })
      finish()
    } catch (reason) { setError(message(reason)) }
    finally { setBusy(false) }
  }
  async function passkey() {
    setBusy(true); setError('')
    try { await signInWithPasskey(); finish() }
    catch (reason) { setError(passkeyMessage(reason, message)) }
    finally { setBusy(false) }
  }
  function startOver() {
    setTicket(''); setError('')
    if (hash.includes('mfa=')) location.hash = 'login'
  }
  return <main className="auth-shell auth-login">
    <aside className="auth-artwork" aria-label="About MossCMS">
      <img className="auth-artwork-image" src="/brand/moss-arch-v2.webp" alt="" />
      <div className="auth-artwork-copy">
        <span className="eyebrow">ROOM TO GROW</span>
        <h2>Your content.<br />Your server.</h2>
      </div>
      <div className="auth-artwork-footer"><span>MossCMS</span><span>Rooted in your control.</span></div>
    </aside>
    <div className="auth-panel">
      <header className="auth-brand"><img className="brand-mark" src="/brand/moss-symbol-v2.png" alt="" width="48" height="48" /><span>Moss<span className="brand-light">CMS</span></span></header>
      {ticket ? <form className="auth-card" onSubmit={verify} aria-labelledby="auth-title" aria-busy={busy}>
        <div className="auth-heading">
          <span className="eyebrow">TWO-STEP SIGN-IN</span>
          <h1 id="auth-title">Enter your code</h1>
          <p>Open your authenticator app and enter the 6-digit code for MossCMS. Lost your phone? Enter one of your recovery codes.</p>
        </div>
        <label>Authentication code<input name="code" required maxLength={40} autoComplete="one-time-code" autoCapitalize="none" spellCheck={false} autoFocus /></label>
        {error && <p className="form-error" role="alert">{error}</p>}
        <Button disabled={busy} type="submit">{busy ? 'Please wait…' : 'Verify and sign in'}{!busy && <ArrowRight size={17} aria-hidden="true" />}</Button>
        <button className="text-button" type="button" onClick={startOver}>Start over</button>
      </form> : <form className="auth-card" onSubmit={submit} aria-labelledby="auth-title" aria-busy={busy}>
        <div className="auth-heading">
          <span className="eyebrow">{!initialized ? 'GET STARTED' : reset ? 'ACCOUNT RECOVERY' : invite && !signingIn ? 'YOUR INVITATION' : 'YOUR WORKSPACE AWAITS'}</span>
          <h1 id="auth-title">{title}</h1>
          <p>{!initialized ? 'Set up the first administrator account.' : reset ? 'Use the email associated with this recovery link.' : invite && !signingIn ? 'Accept your invitation using the invited email address.' : 'Sign in to manage content and your team.'}</p>
        </div>
        {(!initialized || (invite && !signingIn && !me)) && <label>Your name<input name="name" required maxLength={100} autoComplete="name" /></label>}
        {!initialized && <label>Workspace name<input name="workspaceName" required maxLength={100} placeholder="My website" /></label>}
        <label>Email<input name="email" type={login ? 'text' : 'email'} inputMode={login ? 'email' : undefined} required defaultValue={me?.user.email} autoComplete="email" placeholder="you@example.com" /></label>
        {!(invite && me && !signingIn) && <label>{reset ? 'New password' : 'Password'}<input name="password" type="password" required minLength={!initialized || reset || (invite && !signingIn) ? 12 : 1} maxLength={128} aria-describedby={!initialized || reset || (invite && !signingIn) ? 'password-help' : undefined} autoComplete={reset || !initialized || invite ? 'new-password' : 'current-password'} /></label>}
        {(!initialized || reset || (invite && !signingIn)) && <small id="password-help">Use at least 12 characters.</small>}
        {!initialized && <label>Setup token<input name="token" type="password" required /><small>Find MOSS_SETUP_TOKEN in the server’s .env configuration.</small></label>}
        {error && <p className="form-error" role="alert">{error}</p>}
        <Button disabled={busy} type="submit">{busy ? 'Please wait…' : title === 'Welcome back' ? 'Sign in' : invite ? 'Accept invitation' : reset ? 'Set password' : 'Create administrator'}{!busy && <ArrowRight size={17} aria-hidden="true" />}</Button>
        {login && passkeysSupported() && <Button disabled={busy} type="button" variant="outline" onClick={passkey}>Sign in with a passkey</Button>}
        {invite && !me && <button className="text-button" type="button" onClick={() => setSigningIn(!signingIn)}>{signingIn ? 'Return to invitation' : 'Already have an account? Sign in first'}</button>}
        {initialized && !reset && providers.length > 0 && <div className="auth-divider"><span>or continue with</span></div>}
        {initialized && !reset && providers.map(provider => <a className="button button-outline oauth-button" key={provider.id} href={`/auth/oauth/${provider.id}/start${invite ? `?invite=${encodeURIComponent(token)}` : ''}`}>Continue with {provider.name}</a>)}
        {initialized && !invite && !reset && <p className="auth-note">Need help signing in?<br />Ask your server operator for a password recovery link.</p>}
      </form>}
      <footer className="auth-panel-footer"><LockKeyhole size={14} aria-hidden="true" />Self-hosted. Yours to manage.</footer>
    </div>
  </main>
}
