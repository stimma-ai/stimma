/** Pure helpers for deciding when a prompt edit is a fresh prompt rather than an incremental tweak. */

const STOP_WORDS = new Set([
  'a', 'an', 'the', 'in', 'on', 'of', 'with', 'and', 'or', 'to', 'at', 'by', 'for', 'from',
  'is', 'are', 'as', 'into', 'over', 'under', 'near', 'that', 'this', 'his', 'her', 'its', 'their',
])

function contentTokens(prompt: string): Set<string> {
  const withoutComments = prompt
    .split('\n')
    .filter((line) => !line.trimStart().startsWith('#'))
    .join(' ')
  const matches = withoutComments.toLowerCase().match(/[a-z0-9]+/g) || []
  const tokens = new Set<string>()
  for (const w of matches) {
    if (w.length > 1 && !STOP_WORDS.has(w)) tokens.add(w)
  }
  return tokens
}

/**
 * True when `next` is a substantially different prompt from `prev` (e.g. pasted or rewritten
 * from scratch) rather than an incremental edit or expansion of the same prompt.
 */
export function isMajorPromptRewrite(prev: string, next: string): boolean {
  const a = contentTokens(prev)
  const b = contentTokens(next)
  if (a.size < 3 || b.size < 3) return false
  let shared = 0
  for (const tok of a) {
    if (b.has(tok)) shared++
  }
  const minSize = Math.min(a.size, b.size)
  const unionSize = a.size + b.size - shared
  return shared / minSize < 0.25 && shared / unionSize < 0.2
}
