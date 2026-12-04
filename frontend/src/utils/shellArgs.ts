/**
 * Parse a shell-style argument string into an array.
 * Supports single quotes, double quotes, and backslash escaping.
 */
export function parseArgs(argsString: string | null | undefined): string[] {
  if (!argsString || !argsString.trim()) return []

  const args: string[] = []
  let current = ''
  let inSingleQuote = false
  let inDoubleQuote = false
  let escapeNext = false

  for (const char of argsString) {
    if (escapeNext) {
      current += char
      escapeNext = false
      continue
    }
    if (char === '\\' && !inSingleQuote) {
      escapeNext = true
      continue
    }
    if (char === "'" && !inDoubleQuote) {
      inSingleQuote = !inSingleQuote
      continue
    }
    if (char === '"' && !inSingleQuote) {
      inDoubleQuote = !inDoubleQuote
      continue
    }
    if (char === ' ' && !inSingleQuote && !inDoubleQuote) {
      if (current) {
        args.push(current)
        current = ''
      }
      continue
    }
    current += char
  }
  if (current) args.push(current)
  return args
}

/**
 * Serialize an args array back to a shell-style string.
 * Quotes arguments that contain spaces.
 */
export function serializeArgs(argsArray: string[] | null | undefined): string {
  if (!argsArray || argsArray.length === 0) return ''
  return argsArray.map(arg => {
    if (arg.includes(' ') || arg.includes('"') || arg.includes("'")) {
      return `"${arg.replace(/"/g, '\\"')}"`
    }
    return arg
  }).join(' ')
}
