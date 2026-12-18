import { afterEach, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { AuditLog, relativeTime, type AuditEntry } from './AuditLog'

afterEach(cleanup)

const entries: AuditEntry[] = [
  { actor: 'admin@example.test', action: 'token.create', details: { name: 'Website', scopes: [] }, createdAt: '2026-12-13T10:00:00Z' },
  { actor: 'editor@example.test', action: 'entry.save', details: { entryId: 'entry-1234567890', version: 3, status: 'published' }, createdAt: '2026-12-13T09:00:00Z' },
  { actor: 'admin@example.test', action: 'schema.save', details: { key: 'article' }, createdAt: '2026-12-12T09:00:00Z' },
  { actor: 'scheduler', action: 'custom.thing', details: { reason: 'manual', code: 'X' }, createdAt: '2026-12-11T09:00:00Z' },
]
const rows = () => within(screen.getByLabelText('Audit history')).getAllByRole('row').slice(1)

test('renders one row per entry with readable actions and the raw key for unknown actions', () => {
  render(<AuditLog entries={entries} workspace="studio" />)
  expect(rows()).toHaveLength(4)
  expect(rows()[0].textContent).toContain('Created delivery token')
  expect(rows()[0].textContent).toContain('admin@example.test')
  expect(rows()[1].textContent).toContain('Published entry')
  expect(rows()[3].textContent).toContain('custom.thing')
  expect(rows()[3].textContent).toContain('reason: manual')
})

test('shows the exact time on hover and links to the entry and type', () => {
  render(<AuditLog entries={entries} workspace="studio" />)
  const time = rows()[0].querySelector('time')!
  expect(time.getAttribute('dateTime')).toBe('2026-12-13T10:00:00Z')
  expect(time.getAttribute('title')).toContain('2026-12-13T10:00:00Z')
  const entryLink = within(rows()[1]).getByRole('link', { name: 'Entry entry-12' })
  expect(entryLink.getAttribute('href')).toBe('#content?workspace=studio&entry=entry-1234567890')
  expect(within(rows()[2]).getByRole('link', { name: 'Type article' }).getAttribute('href')).toBe('#types')
})

test('keeps the raw payload in a details expander', () => {
  render(<AuditLog entries={entries} />)
  const details = rows()[1].querySelector('details')!
  expect(details.querySelector('summary')!.textContent).toBe('Details')
  expect(JSON.parse(details.querySelector('pre')!.textContent!)).toEqual(entries[1].details)
})

test('the action filter hides other actions', () => {
  render(<AuditLog entries={entries} />)
  fireEvent.change(screen.getByLabelText('Action'), { target: { value: 'token.create' } })
  expect(rows()).toHaveLength(1)
  expect(rows()[0].textContent).toContain('Created delivery token')
})

test('Show more calls the callback and is absent without one', () => {
  const onLoadMore = vi.fn()
  const { rerender } = render(<AuditLog entries={entries} onLoadMore={onLoadMore} />)
  fireEvent.click(screen.getByRole('button', { name: 'Show more' }))
  expect(onLoadMore).toHaveBeenCalledOnce()
  rerender(<AuditLog entries={entries} />)
  expect(screen.queryByRole('button', { name: 'Show more' })).toBeNull()
})

test('tolerates partial rows and an empty log', () => {
  const { rerender } = render(<AuditLog entries={[{ action: 'Saved entry' }]} />)
  expect(screen.getByLabelText('Audit history').textContent).toContain('Saved entry')
  rerender(<AuditLog entries={[]} />)
  expect(screen.getByText('No audit events yet.')).toBeTruthy()
})

test('relativeTime describes past moments', () => {
  const now = new Date('2026-12-13T12:00:00Z')
  expect(relativeTime(new Date('2026-12-13T11:59:50Z'), now)).toBe('just now')
  expect(relativeTime(new Date('2026-12-13T09:00:00Z'), now)).toMatch(/3 hours ago/)
  expect(relativeTime(new Date('2026-12-12T12:00:00Z'), now)).toMatch(/yesterday/)
})
