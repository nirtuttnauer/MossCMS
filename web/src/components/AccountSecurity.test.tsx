import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { AccountSecurity } from './AccountSecurity'
import { rest } from '../lib/api'

vi.mock('../lib/api', async original => ({ ...await original<typeof import('../lib/api')>(), rest: vi.fn() }))
let security = { twoFactor: false, recoveryCodesLeft: 0, passkeys: [] as { id: string; name: string; createdAt: string; lastUsedAt: string | null }[] }
beforeEach(() => {
  vi.clearAllMocks()
  security = { twoFactor: false, recoveryCodesLeft: 0, passkeys: [] }
  vi.mocked(rest).mockImplementation(async (path, method, body) => {
    if (path === '/auth/security') return security
    if (path === '/auth/totp/setup') return { secret: 'ABCDEFGHABCDEFGH', uri: 'otpauth://totp/MossCMS:admin?secret=ABCDEFGHABCDEFGH' }
    if (path === '/auth/totp/enable') {
      if ((body as { code: string }).code !== '123456') throw new Error('That code does not match.')
      security = { ...security, twoFactor: true, recoveryCodesLeft: 2 }
      return { recoveryCodes: ['aaaaa-bbbbb', 'ccccc-ddddd'] }
    }
    if (path === '/auth/totp/disable') { security = { ...security, twoFactor: false }; return { ok: true } }
    throw new Error(`Unexpected ${method} ${path}`)
  })
})
afterEach(() => { cleanup() })

test('turning on two-step sign-in shows the setup key, checks a code, and shows recovery codes once', async () => {
  render(<AccountSecurity />)
  fireEvent.click(await screen.findByRole('button', { name: 'Set up an authenticator app' }))
  expect(((await screen.findByLabelText('Authenticator setup key')) as HTMLInputElement).value).toBe('ABCD EFGH ABCD EFGH')
  expect(screen.getByRole('link', { name: 'open this setup link' }).getAttribute('href')).toContain('otpauth://totp/')
  fireEvent.change(screen.getByLabelText('Code from the app'), { target: { value: '000000' } })
  fireEvent.submit(screen.getByRole('button', { name: 'Turn on two-step sign-in' }).closest('form')!)
  expect((await screen.findByRole('alert')).textContent).toContain('That code does not match.')
  fireEvent.change(screen.getByLabelText('Code from the app'), { target: { value: '123456' } })
  fireEvent.submit(screen.getByRole('button', { name: 'Turn on two-step sign-in' }).closest('form')!)
  expect((await screen.findByLabelText('Recovery codes')).textContent).toBe('aaaaa-bbbbb\nccccc-ddddd')
  expect(await screen.findByText(/Recovery codes left: 2/)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'I saved them' }))
  expect(screen.queryByLabelText('Recovery codes')).toBeNull()
})

test('turning off two-step sign-in asks for a code first', async () => {
  security = { twoFactor: true, recoveryCodesLeft: 10, passkeys: [] }
  render(<AccountSecurity />)
  fireEvent.click(await screen.findByRole('button', { name: 'Turn off two-step sign-in' }))
  expect(vi.mocked(rest).mock.calls.some(([path]) => path === '/auth/totp/disable')).toBe(false)
  fireEvent.change(screen.getByLabelText('Enter a code to turn off two-step sign-in'), { target: { value: '654321' } })
  fireEvent.submit(screen.getByRole('button', { name: 'Turn off' }).closest('form')!)
  expect(await screen.findByText('Two-step sign-in is off.')).toBeTruthy()
  expect(vi.mocked(rest)).toHaveBeenCalledWith('/auth/totp/disable', 'POST', { code: '654321' })
})

test('lists passkeys and asks before removing one', async () => {
  security = { twoFactor: false, recoveryCodesLeft: 0, passkeys: [{ id: 'key-1', name: 'Work laptop', createdAt: '2026-12-01T00:00:00Z', lastUsedAt: null }] }
  render(<AccountSecurity />)
  expect(await screen.findByText('Work laptop')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Remove' }))
  expect(vi.mocked(rest).mock.calls.some(([, method]) => method === 'DELETE')).toBe(false)
  fireEvent.click(screen.getByRole('button', { name: 'Keep' }))
  expect(screen.getByRole('button', { name: 'Remove' })).toBeTruthy()
})
