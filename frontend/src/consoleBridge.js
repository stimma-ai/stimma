/**
 * Forward browser console output to the native app log.
 */

import { desktop, isDesktop } from './desktop'
import { formatConsoleArg, redactSensitiveText } from './utils/consoleRedaction.js'

export { formatConsoleArg, redactSensitiveText }

const forwardedLevels = ['warn', 'error']

const originalConsole = {
  warn: console.warn.bind(console),
  error: console.error.bind(console),
}

let initialized = false

function formatArgs(args) {
  return args.map(formatConsoleArg).join(' ')
}

async function sendToTauri(level, message) {
  try {
    await desktop.log(level, message)
  } catch {
    // Logging must never break the app.
  }
}

function createInterceptor(level) {
  return (...args) => {
    originalConsole[level](...args)
    if (isDesktop()) {
      void sendToTauri(level, formatArgs(args))
    }
  }
}

export function initConsoleBridge() {
  if (initialized || !isDesktop()) return
  initialized = true

  for (const level of forwardedLevels) {
    console[level] = createInterceptor(level)
  }

  window.addEventListener('error', (event) => {
    const message = event.error
      ? formatArgs([event.error])
      : redactSensitiveText(`${event.message} at ${event.filename}:${event.lineno}:${event.colno}`)
    void sendToTauri('error', `[Global Error] ${message}`)
  })

  window.addEventListener('unhandledrejection', (event) => {
    void sendToTauri('error', `[Unhandled Promise Rejection] ${formatArgs([event.reason])}`)
  })
}

export function installVueConsoleHandlers(app) {
  if (!isDesktop()) return

  const previousErrorHandler = app.config.errorHandler
  const previousWarnHandler = app.config.warnHandler

  app.config.errorHandler = (err, instance, info) => {
    const componentName = instance?.$options?.name || instance?.$options?.__name || instance?.type?.name || 'Anonymous'
    void sendToTauri('error', `[Vue Error in ${componentName}] ${redactSensitiveText(info)}\n${formatArgs([err])}`)
    if (previousErrorHandler) {
      previousErrorHandler(err, instance, info)
    } else {
      originalConsole.error(err)
    }
  }

  app.config.warnHandler = (msg, instance, trace) => {
    const componentName = instance?.$options?.name || instance?.$options?.__name || instance?.type?.name || 'Anonymous'
    void sendToTauri('warn', `[Vue warn in ${componentName}] ${redactSensitiveText(msg)}${trace ? `\n${redactSensitiveText(trace)}` : ''}`)
    if (previousWarnHandler) {
      previousWarnHandler(msg, instance, trace)
    } else {
      originalConsole.warn(msg, trace)
    }
  }
}

export function restoreConsoleBridge() {
  for (const level of forwardedLevels) {
    console[level] = originalConsole[level]
  }
  initialized = false
}
