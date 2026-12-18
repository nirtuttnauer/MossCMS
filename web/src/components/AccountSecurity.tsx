import { useEffect, useState, type FormEvent } from 'react'
import { Button } from './ui/button'
import { message, rest } from '../lib/api'
import { addPasskey, passkeyMessage, passkeysSupported, type AccountSecurity as Security } from '../lib/passkeys'

type Setup = { secret: string; uri: string }

export function AccountSecurity() {
  const [security, setSecurity] = useState<Security | null>(null)
  const [setup, setSetup] = useState<Setup | null>(null)
  const [codes, setCodes] = useState<string[]>([])
  const [confirming, setConfirming] = useState<'' | 'disable' | 'codes'>('')
  const [removing, setRemoving] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  async function load() {
    try { setSecurity(await rest<Security>('/auth/security')) }
    catch (reason) { setError(message(reason)) }
  }
  useEffect(() => { void load() }, [])
  async function run(task: () => Promise<void>) {
    if (busy) return
    setBusy(true); setError(''); setNotice('')
    try { await task() }
    catch (reason) { setError(passkeyMessage(reason, message)) }
    finally { setBusy(false) }
  }
  function startSetup() {
    void run(async () => { setCodes([]); setSetup(await rest<Setup>('/auth/totp/setup', 'POST')) })
  }
  function enable(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const code = form.get('code')
    const password = form.get('password')
    void run(async () => {
      const result = await rest<{ recoveryCodes: string[] }>('/auth/totp/enable', 'POST', password === null ? { code } : { code, password })
      setSetup(null); setCodes(result.recoveryCodes)
      setNotice('Two-step sign-in is on. Save your recovery codes now.')
      await load()
    })
  }
  function confirmWithCode(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const code = new FormData(event.currentTarget).get('code')
    const action = confirming
    void run(async () => {
      if (action === 'disable') {
        await rest('/auth/totp/disable', 'POST', { code })
        setCodes([]); setNotice('Two-step sign-in is off.')
      } else {
        const result = await rest<{ recoveryCodes: string[] }>('/auth/totp/recovery-codes', 'POST', { code })
        setCodes(result.recoveryCodes); setNotice('New recovery codes are ready. The old ones no longer work.')
      }
      setConfirming('')
      await load()
    })
  }
  function newPasskey(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const values = new FormData(form)
    const name = String(values.get('name') || '').trim() || 'Passkey'
    const proof = security?.twoFactor ? { code: String(values.get('code') || '') } : { password: String(values.get('password') || '') }
    void run(async () => {
      setSecurity(await addPasskey(name, proof))
      form.reset(); setNotice('Passkey added. You can sign in with it from the sign-in page.')
    })
  }
  function removePasskey(id: string) {
    void run(async () => {
      setSecurity(await rest<Security>(`/auth/passkeys/${encodeURIComponent(id)}`, 'DELETE'))
      setRemoving(''); setNotice('Passkey removed.')
    })
  }
  async function copyCodes() {
    try { await navigator.clipboard.writeText(codes.join('\n')); setNotice('Recovery codes copied.') }
    catch { setNotice('Select and copy the recovery codes above.') }
  }
  return <section className="plain-card" aria-labelledby="account-security-title">
    <h2 id="account-security-title">Sign-in security</h2>
    {error && <p className="form-error" role="alert">{error}</p>}
    {notice && <p className="notice" role="status">{notice}</p>}
    {!security ? !error && <p role="status">Loading sign-in security…</p> : <>
      <h3>Two-step sign-in</h3>
      <p>{security.twoFactor ? `On. After your password, MossCMS asks for a code from your authenticator app. Recovery codes left: ${security.recoveryCodesLeft}.` : 'Off. Turn it on to ask for a code from an authenticator app after your password.'}</p>
      {!security.twoFactor && !setup && <Button disabled={busy} variant="outline" onClick={startSetup}>Set up an authenticator app</Button>}
      {setup && <form className="editor-form" onSubmit={enable}>
        <p>Add MossCMS to your authenticator app (Google Authenticator, 1Password, Authy and similar). On your phone, <a href={setup.uri}>open this setup link</a>, or enter this key by hand:</p>
        <input aria-label="Authenticator setup key" readOnly autoComplete="off" spellCheck={false} value={setup.secret.replace(/(.{4})/g, '$1 ').trim()} />
        <label>Code from the app<input name="code" required inputMode="numeric" autoComplete="one-time-code" maxLength={8} pattern="[0-9 ]{6,8}" /></label>
        {security.hasPassword && <label>Your password, to confirm it is you<input name="password" type="password" required autoComplete="current-password" maxLength={128} /></label>}
        <div className="inline-form"><Button disabled={busy} type="submit">{busy ? 'Checking…' : 'Turn on two-step sign-in'}</Button><Button disabled={busy} type="button" variant="outline" onClick={() => setSetup(null)}>Cancel</Button></div>
      </form>}
      {codes.length > 0 && <div className="notice"><p>Save these recovery codes somewhere safe. Each one signs you in once if you lose your phone. They will not be shown again.</p><pre tabIndex={0} aria-label="Recovery codes">{codes.join('\n')}</pre><div className="inline-form"><Button type="button" variant="outline" onClick={copyCodes}>Copy</Button><Button type="button" variant="outline" onClick={() => setCodes([])}>I saved them</Button></div></div>}
      {security.twoFactor && !confirming && <div className="inline-form"><Button disabled={busy} variant="outline" onClick={() => setConfirming('codes')}>Get new recovery codes</Button><Button disabled={busy} variant="outline" onClick={() => setConfirming('disable')}>Turn off two-step sign-in</Button></div>}
      {confirming && <form className="inline-form" onSubmit={confirmWithCode}><label>{confirming === 'disable' ? 'Enter a code to turn off two-step sign-in' : 'Enter a code to replace your recovery codes'}<input name="code" required maxLength={40} autoComplete="one-time-code" autoCapitalize="none" spellCheck={false} /></label><Button disabled={busy} type="submit">{confirming === 'disable' ? 'Turn off' : 'Replace codes'}</Button><Button disabled={busy} type="button" variant="outline" onClick={() => setConfirming('')}>Cancel</Button></form>}
      <h3>Passkeys</h3>
      <p>Sign in with your fingerprint, face or device PIN instead of a password. A passkey sign-in skips the code step, because your device already checks it is you. To add one, confirm it is you with {security.twoFactor ? 'a code' : 'your password'} first.</p>
      {security.passkeys.map(key => <div className="member-row" key={key.id}><span>{key.name}</span><small>Added {new Date(key.createdAt).toLocaleDateString()}{key.lastUsedAt ? ` · last used ${new Date(key.lastUsedAt).toLocaleDateString()}` : ''}</small>{removing === key.id ? <><Button disabled={busy} onClick={() => removePasskey(key.id)}>Remove passkey</Button><Button disabled={busy} variant="outline" onClick={() => setRemoving('')}>Keep</Button></> : <Button disabled={busy} variant="outline" onClick={() => setRemoving(key.id)}>Remove</Button>}</div>)}
      {!passkeysSupported() ? <p>This browser does not support passkeys.</p>
        : !security.twoFactor && !security.hasPassword ? <p>Turn on two-step sign-in before adding a passkey.</p>
        : <form className="inline-form" onSubmit={newPasskey}>
          <input disabled={busy} name="name" aria-label="Passkey name" placeholder="For example: Work laptop" maxLength={100} />
          {security.twoFactor
            ? <label>Code from your authenticator app or a recovery code<input disabled={busy} name="code" required maxLength={40} autoComplete="one-time-code" autoCapitalize="none" spellCheck={false} /></label>
            : <label>Your password<input disabled={busy} name="password" type="password" required autoComplete="current-password" maxLength={128} /></label>}
          <Button disabled={busy} type="submit">{busy ? 'Waiting for your device…' : 'Add a passkey'}</Button>
        </form>}
    </>}
  </section>
}
