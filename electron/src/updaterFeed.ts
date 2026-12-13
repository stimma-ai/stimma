import * as fs from 'node:fs'
import * as path from 'node:path'

export const UPDATER_FEED_OVERRIDE_FILENAME = 'update-feed-override.txt'

const ALLOWED_CHANNELS = new Set(['production', 'beta', 'canary'])
const CHANNEL_SEGMENT_RE = /(\/stimma\/)(production|beta|canary|sandbox)(\/)/

export interface ResolvedUpdaterFeed {
  url: string
  overridden: boolean
  allowPrerelease: boolean
}

export function updaterFeedConfiguration(url: string) {
  return {
    provider: 'generic' as const,
    url,
    // Cloudflare R2 supports byte ranges, but rejects multipart Range headers.
    // Keep differential downloads enabled using one range per request.
    useMultipleRangeRequest: false,
  }
}

/**
 * Resolve the effective updater feed URL.
 *
 * Production/default sandboxes always use the build-stamped URL unchanged.
 * Isolated non-default sandboxes (such as release bake runs) may drop an
 * `update-feed-override.txt` marker in their data directory containing a
 * Stimma channel name (`beta`, `canary`, or `production`) to switch the
 * channel segment on the same trusted update host. Any other value is
 * ignored and falls back to the packaged URL.
 */
export function resolveUpdaterFeed(
  packagedUrl: string | null | undefined,
  options: { dataDir?: string | null; sandbox?: string | null } = {},
): ResolvedUpdaterFeed | null {
  const base = packagedUrl?.trim()
  if (!base) return null

  const sandbox = options.sandbox?.trim()
  const dataDir = options.dataDir?.trim()
  if (!sandbox || sandbox === 'default' || !dataDir) {
    return { url: base, overridden: false, allowPrerelease: false }
  }

  let rawOverride = ''
  try {
    rawOverride = fs.readFileSync(path.join(dataDir, UPDATER_FEED_OVERRIDE_FILENAME), 'utf8').trim()
  } catch {
    return { url: base, overridden: false, allowPrerelease: false }
  }
  const firstLine = rawOverride.split(/\r?\n/, 1)[0]?.trim() || ''
  if (!firstLine || !ALLOWED_CHANNELS.has(firstLine) || !CHANNEL_SEGMENT_RE.test(base)) {
    return { url: base, overridden: false, allowPrerelease: false }
  }

  return {
    url: base.replace(CHANNEL_SEGMENT_RE, `$1${firstLine}$3`),
    overridden: true,
    allowPrerelease: firstLine !== 'production',
  }
}
