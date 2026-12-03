// Keys the slideshow's hosts add for what they put in its control bar. All
// other slideshow keys stay the slideshow's own.

/** Only plain key presses reach a host: Shift and the chord modifiers keep
 * their slideshow and app meanings (Shift+S still shows the file). */
export function isHostKey(event: { shiftKey?: boolean; metaKey?: boolean; ctrlKey?: boolean; altKey?: boolean }): boolean {
  return !event.shiftKey && !event.metaKey && !event.ctrlKey && !event.altKey
}

/** A sheet's 1–5 on a stars sheet: the rating it sets, null to clear it (the
 * current number again), undefined for any other key. */
export function starsForKey(key: string, current: number | null | undefined): number | null | undefined {
  if (!/^[1-5]$/.test(key)) return undefined
  const stars = Number(key)
  return stars === current ? null : stars
}

/** The artifact panel's `[` (older) and `]` (newer): the version index it
 * steps to, clamped to the versions there are; undefined for any other key. */
export function versionIndexForKey(key: string, index: number, count: number): number | undefined {
  const step = key === '[' ? -1 : key === ']' ? 1 : 0
  if (!step) return undefined
  return Math.max(0, Math.min(count - 1, index + step))
}

export type FlowApproval = 'awaiting' | 'approved' | 'pending' | 'failed'
export type FlowKeyAction = 'approve' | 'next' | 'replace' | 'unapprove'

/** Flow's ↑/W and ↓/S on a candidate. Awaiting: ↑ approves (and moves on), ↓
 * replaces it. Approved: ↑ moves on, ↓ unapproves. Otherwise the slideshow's
 * own meaning (the interval) stands. */
export function flowActionForKey(key: string, state: FlowApproval | null | undefined): FlowKeyAction | null {
  const up = key === 'ArrowUp' || key === 'w'
  const down = key === 'ArrowDown' || key === 's'
  if (state === 'awaiting') return up ? 'approve' : down ? 'replace' : null
  if (state === 'approved') return up ? 'next' : down ? 'unapprove' : null
  return null
}

/** Auto-trash shows its time left beside the clock only in the last hour
 * (formatRemainingTime gives plain minutes then). */
export function expiresSoon(remaining: string | null | undefined): boolean {
  return /^\d+m$/.test(remaining ?? '')
}
