/**
 * Toast notification system.
 *
 * Provides reactive toast notifications that can be triggered from anywhere
 * in the app, including WebSocket handlers.
 *
 * Singleton pattern - all components share the same toast queue.
 */
import { ref, readonly } from 'vue'

export type ToastType = 'success' | 'error' | 'warning' | 'info'

export interface ToastAction {
  label: string
  onClick: () => void
  /** The action only opens what the toast is about, so pressing the toast anywhere does it. */
  opens?: boolean
}

/** Pictures a toast carries (a chat's results): tap one to view it. */
export interface ToastMedia {
  mediaIds: number[]
  onMedia: (mediaId: number, index: number) => void
}

export interface Toast {
  id: number
  message: string
  type: ToastType
  duration: number
  action?: ToastAction
  media?: ToastMedia
  /** 0 to 100: work still running. The toast stays up until it is closed. */
  progress?: number
}

// Global reactive state (shared across all components using this composable)
const toasts = ref<Toast[]>([])
let nextId = 1
const timers = new Map<number, ReturnType<typeof setTimeout>>()

/**
 * Add a toast notification
 * @param message - The message to display
 * @param type - Toast type (success, error, warning, info)
 * @param duration - Duration in ms before auto-dismiss (0 = no auto-dismiss)
 * @param repeats - Show it even when the same message is already up, for an action that belongs to this one
 * @returns The toast id
 */
function addToast(message: string, type: ToastType = 'info', duration: number = 4000, action?: ToastAction, media?: ToastMedia, repeats = false): number {
  // The same message already on screen (a repeated failure, a run retried in a loop)
  // shows once, not as a stack.
  const showing = !repeats && toasts.value.find(t => t.message === message && t.type === type)
  if (showing) return showing.id
  const id = nextId++
  const toast: Toast = { id, message, type, duration, action, media }

  toasts.value.push(toast)

  startTimer(toast)

  return id
}

/** A toast for work in progress, updated in place. */
function addProgressToast(message: string, action?: ToastAction) {
  const id = nextId++
  toasts.value.push({ id, message, type: 'info', duration: 0, action, progress: 0 })
  return {
    update(message: string, progress: number) {
      const toast = toasts.value.find(t => t.id === id)
      if (toast) Object.assign(toast, { message, progress })
    },
    close: () => removeToast(id),
  }
}

/** Auto-remove after the toast's duration (0 = stays until dismissed). */
function startTimer(toast: Toast): void {
  if (toast.duration <= 0) return
  clearTimeout(timers.get(toast.id))
  timers.set(toast.id, setTimeout(() => removeToast(toast.id), toast.duration))
}

/** Keep a toast up while the pointer is on it. */
function holdToast(id: number): void {
  clearTimeout(timers.get(id))
}

/** The pointer left: the toast gets its full time again. */
function releaseToast(id: number): void {
  const toast = toasts.value.find(t => t.id === id)
  if (toast) startTimer(toast)
}

/** Log a failed user action and show its concise failure message. */
export function reportActionError(message: string, error: unknown): void {
  console.error(message, error)
  addToast(message, 'error')
}

/**
 * Remove a toast by id
 */
function removeToast(id: number): void {
  clearTimeout(timers.get(id))
  timers.delete(id)
  const index = toasts.value.findIndex(t => t.id === id)
  if (index !== -1) {
    toasts.value.splice(index, 1)
  }
}

/**
 * Clear all toasts
 */
function clearToasts(): void {
  timers.forEach(timer => clearTimeout(timer))
  timers.clear()
  toasts.value = []
}

/**
 * Composable for toast notifications.
 * Returns a shared reactive reference to the toasts array and methods.
 */
export function useToasts() {
  return {
    // Reactive state (readonly to prevent external mutation)
    toasts: readonly(toasts),

    // Methods
    addToast,
    removeToast,
    holdToast,
    releaseToast,
    clearToasts
  }
}

// Export methods directly for use outside of Vue components (e.g., WebSocket handlers)
export { addToast, addProgressToast, removeToast, clearToasts }
