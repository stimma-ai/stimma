// Clip lengths and job time left, as Tool View shows them.

/** A clip's length: "0:08", "6:02", "1:04:10". */
export function formatClipLength(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds <= 0) return ''
  const total = Math.round(seconds)
  const h = Math.floor(total / 3600)
  const m = Math.floor((total % 3600) / 60)
  const s = total % 60
  const ss = String(s).padStart(2, '0')
  return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${ss}` : `${m}:${ss}`
}

/** Time left on a run, in the app's countdown style: "29m", "1h 12m". */
export function formatTimeLeft(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return ''
  const minutes = Math.max(1, Math.ceil(seconds / 60))
  if (minutes < 60) return `${minutes}m`
  const h = Math.floor(minutes / 60)
  const m = minutes % 60
  return m ? `${h}h ${m}m` : `${h}h`
}

// Enough to estimate from: half a minute of watching, and at least 1% of
// the work done in that time. Short jobs finish before this and never show one.
const MIN_WATCH_MS = 30_000
const MIN_PROGRESS = 0.01

export interface ProgressAnchor { t: number, p: number }

/** Seconds left, from where the run was first seen working to now, or null. */
export function estimateTimeLeft(anchor: ProgressAnchor | null | undefined, progress: number, now: number): number | null {
  if (!anchor || !(progress > 0) || progress >= 1) return null
  const dt = now - anchor.t
  const dp = progress - anchor.p
  if (dt < MIN_WATCH_MS || dp < MIN_PROGRESS) return null
  return ((1 - progress) * dt) / dp / 1000
}
