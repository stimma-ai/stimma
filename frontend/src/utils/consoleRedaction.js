/**
 * Redact sensitive query parameters and prevent structured object serialization
 * when forwarding console output to native app logs.
 */

export function redactSensitiveText(text) {
  return String(text).replace(
    /([?&](?:pin|token|api_key|key|prompt|prompt_query|similar_to_text|q|query|search|path|file_path|source_path)=)([^&\s'"`]+)/gi,
    '$1[redacted]',
  )
}

export function formatConsoleArg(arg) {
  if (arg === null) return 'null'
  if (arg === undefined) return 'undefined'
  if (arg instanceof Error) {
    const base = `${arg.name}: ${arg.message}${arg.stack ? `\n${arg.stack}` : ''}`
    return redactSensitiveText(base)
  }
  if (typeof arg === 'object') {
    if (Array.isArray(arg)) {
      return `[Array(${arg.length})]`
    }
    const ctorName = arg.constructor && arg.constructor.name && arg.constructor.name !== 'Object'
      ? arg.constructor.name
      : 'Object'
    return `[${ctorName}]`
  }
  return redactSensitiveText(arg)
}
