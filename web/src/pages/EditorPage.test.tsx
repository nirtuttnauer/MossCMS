import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { gql, type Entry } from '../lib/api'
import { Content } from './Content'
import { Types } from './Types'
import { PublicationQueue } from './PublicationQueue'
import { EntryEditor } from './EntryEditor'

vi.mock('../lib/api', async original => ({ ...await original<typeof import('../lib/api')>(), gql: vi.fn() }))
const types = [{ id: 'article-type', key: 'article', name: 'Articles', version: 1, fields: [{ name: 'title', type: 'text', required: true }] }]
const entry: Entry = { id: 'article-id', typeKey: 'article', slug: 'thoughtful-design', title: 'Thoughtful design', data: { title: 'Thoughtful design' }, status: 'draft', version: 1, updatedAt: '2026-10-11T12:00:00Z', isLive: false, hasUnpublishedChanges: false }
beforeEach(() => {
  history.replaceState(null, '', '#content')
  vi.spyOn(window, 'confirm').mockReturnValue(true)
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  vi.mocked(gql).mockImplementation(async () => ({ entries: { nodes: [entry], total: 1, hasNextPage: false, endCursor: null }, contentGroups: [{ key: 'article', name: 'Articles', count: 1 }], assets: [], publicationQueue: { nodes: [entry], total: 1 } }))
})
afterEach(() => { cleanup(); history.replaceState(null, '', '#content'); vi.restoreAllMocks() })

test('entry editing replaces the library and returning preserves the type filter', async () => {
  render(<Content types={types} role="editor" onChanged={vi.fn()} />)
  fireEvent.change(screen.getByRole('combobox', { name: 'Content type' }), { target: { value: 'article' } })
  fireEvent.click(await screen.findByRole('button', { name: 'Edit' }))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.queryByRole('region', { name: 'Entries' })).toBeNull()
  expect(document.activeElement).toBe(screen.getByRole('heading', { level: 1, name: entry.title }))
  expect(new URLSearchParams(location.hash.split('?')[1]).get('entry')).toBe(entry.id)
  fireEvent.click(screen.getByRole('button', { name: 'Back to content' }))
  expect(screen.getByRole('region', { name: 'Entries' })).toBeTruthy()
  expect((screen.getByRole('combobox', { name: 'Content type' }) as HTMLSelectElement).value).toBe('article')
})

test('new entry is a page that closes when browser history returns to the library', async () => {
  render(<Content types={types} role="editor" onChanged={vi.fn()} />)
  fireEvent.click(screen.getByRole('button', { name: 'New entry' }))
  expect(new URLSearchParams(location.hash.split('?')[1]).get('entry')).toBe('new')
  expect(screen.getByRole('heading', { level: 1, name: 'New entry' })).toBeTruthy()
  history.replaceState(null, '', '#content')
  window.dispatchEvent(new PopStateEvent('popstate'))
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Back to content' })).toBeNull())
})

test('content type builder replaces its list and returns without a dialog', () => {
  render(<Types types={types} role="admin" onChanged={vi.fn()} />)
  fireEvent.click(screen.getByRole('button', { name: 'New type' }))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Edit schema' })).toBeNull()
  expect(screen.getByRole('complementary', { name: 'Content type previews' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Back to content types' }))
  expect(screen.getByRole('button', { name: 'Edit schema' })).toBeTruthy()
})

test('publication editing uses the same page and returns to the queue', async () => {
  render(<PublicationQueue types={types} role="editor" onChanged={vi.fn()} />)
  fireEvent.click(await screen.findByRole('button', { name: 'Edit / replace schedule' }))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Refresh queue' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Back to publications' }))
  expect(screen.getByRole('button', { name: 'Refresh queue' })).toBeTruthy()
})

function editor(role: string, onSaved = vi.fn()) {
  vi.mocked(gql).mockImplementation(async query => query.includes('saveEntry(') ? { saveEntry: { ...entry, status: 'published' } } : { entries: { nodes: [] }, assets: [] })
  render(<EntryEditor entry={entry} initialType="article" types={types} editable={role !== 'reader'} role={role} onClose={vi.fn()} onSaved={onSaved} />)
  return { onSaved, form: screen.getByRole('button', { name: 'Save draft' }).closest('form')! }
}
const publishCalls = () => vi.mocked(gql).mock.calls.filter(([query]) => query.includes('saveEntry('))

test('Ctrl+S saves a draft without publishing', async () => {
  const { onSaved, form } = editor('editor')
  fireEvent.keyDown(form, { key: 's', ctrlKey: true })
  await waitFor(() => expect(onSaved).toHaveBeenCalledWith(expect.stringMatching(/^Draft saved/), expect.anything()))
  expect(publishCalls()).toHaveLength(0)
})

test('Publish now is one click from draft mode and shows its shortcut', async () => {
  const { onSaved } = editor('editor')
  const publish = screen.getByRole('button', { name: 'Publish now' })
  expect(publish.getAttribute('aria-keyshortcuts')).toBe('Control+Enter Meta+Enter')
  expect(publish.getAttribute('title')).toMatch(/Enter\)$/)
  expect(screen.getByRole('button', { name: 'Save draft' }).getAttribute('title')).toMatch(/S\)$/)
  fireEvent.click(publish)
  await waitFor(() => expect(publishCalls()).toHaveLength(1))
  expect(publishCalls()[0][1]).toMatchObject({ status: 'published', id: entry.id })
  await waitFor(() => expect(onSaved).toHaveBeenCalledWith(expect.stringMatching(/^Published in CMS/)))
})

test('Ctrl+Enter and Cmd+Enter publish through the same path as the Publish button', async () => {
  const { form } = editor('editor')
  fireEvent.keyDown(form, { key: 'Enter', metaKey: true })
  await waitFor(() => expect(publishCalls()).toHaveLength(1))
  expect(publishCalls()[0][1]).toMatchObject({ status: 'published', id: entry.id })
})

test('in scheduled mode Ctrl+Enter schedules instead of publishing now', async () => {
  const { form } = editor('editor')
  fireEvent.click(screen.getByRole('button', { name: /^Scheduled publication/ }))
  expect(screen.queryByRole('button', { name: 'Publish now' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Schedule publication' })).toBeTruthy()
  fireEvent.keyDown(form, { key: 'Enter', ctrlKey: true })
  await waitFor(() => expect(publishCalls()).toHaveLength(1))
  expect(publishCalls()[0][1]).toMatchObject({ status: 'scheduled' })
})

test('authors get no Publish button and Ctrl+Enter does nothing', async () => {
  const { form } = editor('author')
  expect(screen.queryByRole('button', { name: 'Publish now' })).toBeNull()
  const event = fireEvent.keyDown(form, { key: 'Enter', ctrlKey: true })
  expect(event).toBe(true)
  await new Promise(resolve => setTimeout(resolve, 20))
  expect(publishCalls()).toHaveLength(0)
})

test('readers get no save or publish actions and shortcuts do nothing', async () => {
  vi.mocked(gql).mockImplementation(async () => ({ entries: { nodes: [] }, assets: [] }))
  render(<EntryEditor entry={entry} initialType="article" types={types} editable={false} role="reader" onClose={vi.fn()} onSaved={vi.fn()} />)
  expect(screen.queryByRole('button', { name: 'Save draft' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Publish now' })).toBeNull()
  fireEvent.keyDown(window, { key: 's', ctrlKey: true })
  fireEvent.keyDown(window, { key: 'Enter', ctrlKey: true })
  await new Promise(resolve => setTimeout(resolve, 20))
  expect(vi.mocked(gql).mock.calls.some(([query]) => query.includes('saveEntry(') || query.includes('saveDraft('))).toBe(false)
})

test('when review is required the shortcut still goes through the server approval check', async () => {
  const { ApiError } = await import('../lib/api')
  vi.mocked(gql).mockImplementation(async query => { if (query.includes('saveEntry(')) throw new ApiError('Approve this revision before publishing.', 'FORBIDDEN'); return { entries: { nodes: [] }, assets: [] } })
  const onSaved = vi.fn()
  const reviewed = [{ ...types[0], reviewRequired: true }]
  render(<EntryEditor entry={entry} initialType="article" types={reviewed} editable role="editor" onClose={vi.fn()} onSaved={onSaved} />)
  expect(screen.getByText(/Publish and schedule stay blocked until another person approves/)).toBeTruthy()
  fireEvent.keyDown(screen.getByRole('button', { name: 'Publish now' }).closest('form')!, { key: 'Enter', ctrlKey: true })
  expect((await screen.findByRole('alert')).textContent).toContain('Approve this revision before publishing.')
  expect(publishCalls()).toHaveLength(1)
  expect(onSaved).not.toHaveBeenCalled()
})
