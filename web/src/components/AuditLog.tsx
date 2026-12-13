import { useState } from 'react'
import { Button } from './ui/button'
import { contentHash, readContentRoute } from '../lib/navigation'

export type AuditEntry = {
  actor?: string
  action?: string
  details?: Record<string, unknown> | null
  createdAt?: string
}

export const ACTION_LABELS: Record<string, string> = {
  'account.login': 'Signed in',
  'account.oauth': 'Signed in with a provider',
  'account.setup': 'Set up the first account',
  'account.recovery.issue': 'Issued an account recovery link',
  'account.invite.accept': 'Accepted an invitation',
  'account.reset.accept': 'Used an account recovery link',
  'asset.upload': 'Uploaded asset',
  'draft_token.issue': 'Created drafts token',
  'draft_token.revoke': 'Revoked drafts token',
  'entry.save': 'Saved entry',
  'entry.delete': 'Deleted entry',
  'entry.move': 'Moved entry to another type',
  'entry.publish': 'Published scheduled entry',
  'entry.unpublish': 'Unpublished entry',
  'entry.schedule_cancel': 'Cancelled scheduled publication',
  'entry.schedule_retry': 'Retried scheduled publication',
  'entry.schedule_failed': 'Scheduled publication failed',
  'preview.issue': 'Opened draft preview',
  'preview.revoke': 'Revoked draft preview',
  'project.claim': 'Claimed workspace',
  'project.create': 'Created workspace',
  'project.rename': 'Renamed workspace',
  'project.locales': 'Changed workspace locales',
  'project.permissions': 'Changed custom permissions',
  'project.preview': 'Changed website preview origin',
  'release.create': 'Created release',
  'release.add': 'Added entry to release',
  'release.remove': 'Removed entry from release',
  'release.schedule': 'Scheduled release',
  'release.cancel': 'Cancelled release',
  'release.published': 'Published release',
  'release.failed': 'Release failed',
  'review.submit': 'Requested review',
  'review.approve': 'Approved review',
  'review.return': 'Returned for changes',
  'schema.save': 'Saved content type',
  'schema.delete': 'Deleted content type',
  'schema.review': 'Changed review requirement',
  'team.invite': 'Invited teammate',
  'team.invitation.revoke': 'Revoked invitation',
  'team.remove': 'Removed teammate',
  'team.role': 'Changed teammate role',
  'token.create': 'Created delivery token',
  'token.revoke': 'Revoked delivery token',
  'webhook.create': 'Added webhook',
  'webhook.disable': 'Disabled webhook',
  'workspace.export': 'Exported workspace',
  'workspace.import': 'Imported workspace',
}

const SAVED_STATUS_LABELS: Record<string, string> = {
  draft: 'Saved draft',
  published: 'Published entry',
  scheduled: 'Scheduled entry',
}

export function auditActionLabel(entry: AuditEntry) {
  const action = entry.action || 'unknown'
  const status = entry.details?.status
  if (action === 'entry.save' && typeof status === 'string' && SAVED_STATUS_LABELS[status]) return SAVED_STATUS_LABELS[status]
  return ACTION_LABELS[action] || action
}

const UNITS: [Intl.RelativeTimeFormatUnit, number][] = [
  ['year', 365 * 24 * 3600],
  ['month', 30 * 24 * 3600],
  ['week', 7 * 24 * 3600],
  ['day', 24 * 3600],
  ['hour', 3600],
  ['minute', 60],
]

export function relativeTime(date: Date, now = new Date()) {
  const seconds = Math.round((date.getTime() - now.getTime()) / 1000)
  const format = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' })
  for (const [unit, size] of UNITS) {
    if (Math.abs(seconds) >= size) return format.format(Math.round(seconds / size), unit)
  }
  return Math.abs(seconds) < 45 ? 'just now' : format.format(seconds, 'second')
}

function text(value: unknown) {
  if (value === null || value === undefined) return ''
  return typeof value === 'object' ? JSON.stringify(value) : String(value)
}

function Target({ entry, workspace }: { entry: AuditEntry; workspace?: string }) {
  const details = entry.details || {}
  const entryId = typeof details.entryId === 'string' ? details.entryId : ''
  if (entryId) {
    const label = `Entry ${entryId.slice(0, 8)}`
    if (entry.action === 'entry.delete') return <span title={entryId}>{label}</span>
    const href = contentHash({ ...readContentRoute(undefined, '#content'), workspace: workspace || '', entry: entryId })
    return <a className="text-link" href={href} title={entryId}>{label}</a>
  }
  if (entry.action?.startsWith('schema.') && typeof details.key === 'string') {
    return entry.action === 'schema.delete' ? <span>Type <code>{details.key}</code></span> : <a className="text-link" href="#types">Type <code>{details.key}</code></a>
  }
  if (typeof details.releaseId === 'string') return <a className="text-link" href="#releases" title={details.releaseId}>Release {details.releaseId.slice(0, 8)}</a>
  const pairs = Object.entries(details).filter(([, value]) => value !== null && value !== undefined && value !== '').slice(0, 3)
  if (!pairs.length) return <span className="muted">—</span>
  return <span>{pairs.map(([key, value]) => `${key}: ${text(value)}`).join(' · ')}</span>
}

export function AuditLog({ entries, workspace, onLoadMore, loadingMore = false, disabled = false }: {
  entries: AuditEntry[]
  workspace?: string
  onLoadMore?: () => void
  loadingMore?: boolean
  disabled?: boolean
}) {
  const [filter, setFilter] = useState('')
  const actions = [...new Set(entries.map(entry => entry.action || 'unknown'))].sort((a, b) => auditActionLabel({ action: a }).localeCompare(auditActionLabel({ action: b })))
  const visible = filter ? entries.filter(entry => (entry.action || 'unknown') === filter) : entries
  const now = new Date()
  if (!entries.length) return <p>No audit events yet.</p>
  return <div className="audit-log">
    <label className="audit-filter">Action
      <select value={filter} onChange={event => setFilter(event.target.value)}>
        <option value="">All actions</option>
        {actions.map(action => <option key={action} value={action}>{ACTION_LABELS[action] || action}</option>)}
      </select>
    </label>
    <div className="table-scroll" tabIndex={0} aria-label="Audit history">
      <table>
        <caption className="sr-only">Audit history, newest first</caption>
        <thead><tr><th scope="col">WHEN</th><th scope="col">WHO</th><th scope="col">ACTION</th><th scope="col">WHAT</th><th scope="col"><span className="sr-only">Details</span></th></tr></thead>
        <tbody>{visible.map((entry, index) => {
          const date = entry.createdAt ? new Date(entry.createdAt) : null
          const valid = date && !Number.isNaN(date.getTime())
          return <tr key={`${entry.createdAt}:${entry.action}:${index}`}>
            <td>{valid ? <time dateTime={entry.createdAt} title={`${date.toLocaleString()} (${entry.createdAt})`}>{relativeTime(date, now)}</time> : '—'}</td>
            <td>{entry.actor || '—'}</td>
            <td title={entry.action}>{auditActionLabel(entry)}</td>
            <td><Target entry={entry} workspace={workspace} /></td>
            <td><details><summary>Details</summary><pre>{JSON.stringify(entry.details ?? {}, null, 2)}</pre></details></td>
          </tr>
        })}</tbody>
      </table>
    </div>
    {!visible.length && <p>No events match this action.</p>}
    {onLoadMore && <Button type="button" variant="outline" disabled={disabled || loadingMore} onClick={onLoadMore}>{loadingMore ? 'Loading more…' : 'Show more'}</Button>}
  </div>
}
