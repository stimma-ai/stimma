export type FollowupMode = 'steer' | 'queue'

export const FOLLOWUP_MODE_PREF_KEY = 'chat_followup_mode'

export function normalizeFollowupMode(value: unknown): FollowupMode {
  if (typeof value === 'string') {
    return value === 'queue' ? 'queue' : 'steer'
  }
  if (value && typeof value === 'object' && 'mode' in value) {
    return (value as { mode?: unknown }).mode === 'queue' ? 'queue' : 'steer'
  }
  return 'steer'
}

export function oppositeFollowupMode(mode: FollowupMode): FollowupMode {
  return mode === 'steer' ? 'queue' : 'steer'
}

export function formatFollowupShortcutHint(
  mode: FollowupMode,
  options: { hasEditableQueued?: boolean; isMac?: boolean } = {},
): string {
  const isMac = options.isMac ?? (typeof navigator !== 'undefined' && /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent || ''))
  const alt = isMac ? '⌥' : 'Alt+'
  const shiftAlt = isMac ? '⇧⌥' : 'Shift+Alt+'
  const primary = mode === 'steer' ? 'steer' : 'queue'
  const secondary = mode === 'steer' ? 'queue' : 'steer'
  const parts = [
    `Enter to ${primary}`,
    `${alt}Enter to ${secondary}`,
    `${shiftAlt}Enter to restart`,
  ]
  if (options.hasEditableQueued) {
    parts.push(`${alt}↑ to edit queued`)
  }
  return parts.join(' · ')
}
