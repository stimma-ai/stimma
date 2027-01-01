/**
 * Sandboxed preload: exposes the DesktopBridge contract as
 * window.stimmaDesktop via contextBridge. Individually named, typed methods
 * only — no raw ipcRenderer, no generic command dispatcher.
 *
 * Method set must stay in lockstep with frontend/src/desktop/types.ts
 * (enforced by electron/tests/bridge-contract.test.ts).
 */

import { contextBridge, ipcRenderer, webUtils } from 'electron'

// Lifecycle events are DOM events, shared with the phone shells. They expose
// no IPC methods or private native state to page scripts.
ipcRenderer.on('stimma:app-active', (_event, active: boolean) => {
  window.dispatchEvent(new CustomEvent('stimma:app-active', { detail: active }))
})

// ---- WKWebView localStorage import (Tauri→Electron migration) --------------
// Preload runs before any page script, so keys written here are visible to
// module-init reads (profileId, stimma_bundle_id). Only absent keys are
// written; the main process gates the dump behind a one-shot marker.
try {
  const legacyDump = ipcRenderer.sendSync('stimma:legacy-storage-dump') as
    | Record<string, string>
    | null
  if (legacyDump) {
    let written = 0
    for (const [key, value] of Object.entries(legacyDump)) {
      if (window.localStorage.getItem(key) === null) {
        window.localStorage.setItem(key, value)
        written++
      }
    }
    ipcRenderer.send('stimma:legacy-storage-imported', written)
  }
} catch (e) {
  // Never block app boot on the import; the marker stays unset so the next
  // launch retries.
  console.error('[legacy-storage] import failed in preload:', e)
}

function invoke<T>(channel: string, ...args: unknown[]): Promise<T> {
  return ipcRenderer.invoke(channel, ...args) as Promise<T>
}

// Streaming events (voice download/transcript) arrive on dedicated channels;
// each start call installs exactly one listener, removed when the stream ends.
function subscribeStream(
  channel: string,
  onEvent: (ev: unknown) => void,
): () => void {
  const listener = (_event: unknown, payload: unknown) => {
    onEvent(payload)
  }
  ipcRenderer.on(channel, listener)
  return () => ipcRenderer.removeListener(channel, listener)
}

const stimmaDesktop = {
  kind: 'electron' as const,

  // ---- app / backend -------------------------------------------------------
  getBackendPort: () => invoke<number>('stimma:get-backend-port'),
  getAppVersion: () => invoke<string>('stimma:get-app-version'),
  relaunch: () => invoke<void>('stimma:relaunch'),
  log: (level: string, message: string) => invoke<void>('stimma:log', level, message),

  // ---- multi-device --------------------------------------------------------
  mdGetState: () =>
    invoke<{
      activeDeviceId: string
      connectionState: 'connecting' | 'ready' | 'unreachable'
      devices: unknown[]
      localDeviceId: string
    }>('stimma:md-get-state'),
  mdRefreshDevices: () => invoke<unknown[]>('stimma:md-refresh-devices'),
  /** This physical computer, never the device the window is driving. */
  mdLocalStatus: () => invoke<Record<string, unknown>>('stimma:md-local-status'),
  mdSetLocalServing: (enabled: boolean) =>
    invoke<Record<string, unknown>>('stimma:md-set-local-serving', enabled),
  mdRenameLocal: (name: string) =>
    invoke<Record<string, unknown>>('stimma:md-rename-local', name),
  mdForgetDevice: (deviceId: string) => invoke<void>('stimma:md-forget-device', deviceId),
  /** Account sign-in/out for THIS install, never the device the window is on. */
  authLocal: (method: 'GET' | 'POST', path: string, body?: unknown) =>
    invoke<{ ok: boolean; status: number; data: unknown }>(
      'stimma:auth-local',
      method,
      path,
      body ?? null,
    ),
  mdSetActiveDevice: (deviceId: string) =>
    invoke<string>('stimma:md-set-active-device', deviceId),
  mdUseLocalServer: () => invoke<string>('stimma:md-use-local-server'),
  mdRetry: () => invoke<string>('stimma:md-retry'),
  /** Main pushes every connection transition; returns an unsubscribe fn. */
  mdOnConnectionState: (onEvent: (state: unknown) => void) =>
    subscribeStream('stimma:connection-state', onEvent),

  // ---- windows / profiles --------------------------------------------------
  getWindowProfile: () => invoke<string | null>('stimma:get-window-profile'),
  reportWindowProfile: (profileId: string) =>
    invoke<void>('stimma:report-window-profile', profileId),
  openProfileWindow: (profileId: string) =>
    invoke<void>('stimma:open-profile-window', profileId),
  closeDeletedProfileWindow: () => invoke<boolean>('stimma:close-deleted-profile-window'),
  closeCurrentWindow: () => invoke<void>('stimma:close-current-window'),
  setWindowTitle: (title: string) => invoke<void>('stimma:set-window-title', title),
  setKeepScreenAwake: (active: boolean) => invoke<void>('stimma:set-keep-screen-awake', active),
  setWindowSize: (width: number, height: number) =>
    invoke<void>('stimma:set-window-size', width, height),
  focusCurrentWindow: () => invoke<void>('stimma:focus-current-window'),

  // ---- shell ---------------------------------------------------------------
  openExternal: (url: string) => invoke<void>('stimma:open-external', url),
  openAuthUrl: (url: string) => invoke<void>('stimma:open-auth-url', url),
  openPath: (path: string) => invoke<void>('stimma:open-path', path),
  revealItemInDir: (path: string) => invoke<void>('stimma:reveal-item', path),

  // ---- clipboard -----------------------------------------------------------
  writeClipboardText: (text: string) => invoke<void>('stimma:clipboard-write-text', text),

  // ---- dialogs -------------------------------------------------------------
  pickDirectory: (options?: { title?: string; defaultPath?: string }) =>
    invoke<string | null>('stimma:pick-directory', options ?? {}),

  // ---- export destinations --------------------------------------------------
  pickSaveFile: (options?: { title?: string; directory?: string; filename?: string }) =>
    invoke<{ path: string; folder: string } | null>('stimma:pick-save-file', options ?? {}),
  pickExportFolder: (options?: { title?: string; defaultPath?: string }) =>
    invoke<string | null>('stimma:pick-export-folder', options ?? {}),
  canUseExportFolder: (folder: string) =>
    invoke<boolean>('stimma:can-use-export-folder', folder),
  writeExportFile: (path: string, data: Uint8Array) =>
    invoke<void>('stimma:write-export-file', path, data),
  writeExportFileIn: (folder: string, relativePath: string, data: Uint8Array) =>
    invoke<string>('stimma:write-export-file-in', folder, relativePath, data),
  makeExportFolder: (parent: string, name: string) =>
    invoke<string>('stimma:make-export-folder', parent, name),
  knownFolder: (kind: string) => invoke<string | null>('stimma:known-folder', kind),

  // ---- downloads -----------------------------------------------------------
  saveToDownloads: (filename: string, data: Uint8Array) =>
    invoke<string>('stimma:save-to-downloads', filename, data),

  // ---- print ---------------------------------------------------------------
  print: () => invoke<void>('stimma:print'),

  // ---- drag-out ------------------------------------------------------------
  startNativeDrag: (items: string[], previewImage?: string) =>
    invoke<void>('stimma:start-native-drag', items, previewImage ?? null),
  cacheRemoteFile: (filename: string, data: Uint8Array, expectedGeneration?: number) =>
    invoke<string>('stimma:cache-remote-file', filename, data, expectedGeneration ?? null),
  getDragCacheGeneration: () => invoke<number>('stimma:get-drag-cache-generation'),
  clearDragCache: () => invoke<void>('stimma:clear-drag-cache'),
  evictDragCachePaths: (paths: string[]) => invoke<number>('stimma:evict-drag-cache-paths', paths),
  onDragCacheCleared: (onEvent: () => void) =>
    subscribeStream('stimma:drag-cache-cleared', () => onEvent()),
  embedMetadata: (req: unknown) => invoke<string | null>('stimma:embed-metadata', req),
  isShiftKeyDown: () => invoke<boolean>('stimma:is-shift-key-down'),

  // ---- surgical media cache ------------------------------------------------
  evictMediaCacheHashes: (dbGuid: string, hashes: string[]) =>
    invoke<number>('stimma:evict-media-cache-hashes', dbGuid, hashes),
  invalidateMediaCacheWrites: (dbGuid: string) =>
    invoke<void>('stimma:invalidate-media-cache-writes', dbGuid),
  listMediaCacheHashes: (dbGuid: string) =>
    invoke<string[]>('stimma:list-media-cache-hashes', dbGuid),
  clearMediaCache: (dbGuid?: string) =>
    invoke<void>('stimma:clear-media-cache', dbGuid ?? null),
  syncMediaCacheProfileStates: (states: Array<{ dbGuid: string; hasPin: boolean }>) =>
    invoke<void>('stimma:sync-media-cache-profile-states', states),

  // ---- voice ---------------------------------------------------------------
  voiceModelStatus: () => invoke<boolean>('stimma:voice-model-status'),
  voiceDownloadModel: async (onEvent: (ev: unknown) => void) => {
    const unsubscribe = subscribeStream('stimma:voice-download-event', onEvent)
    try {
      await invoke<void>('stimma:voice-download-model')
    } finally {
      unsubscribe()
    }
  },
  voiceStart: async (onEvent: (ev: unknown) => void) => {
    // Transcript events keep flowing until voiceStop/voiceCancel resolves;
    // the main process stops emitting after the session ends, and the next
    // voiceStart replaces the listener.
    replaceVoiceSessionListener(onEvent)
    await invoke<void>('stimma:voice-start')
  },
  voiceStop: () => invoke<string>('stimma:voice-stop'),
  voiceCancel: () => invoke<void>('stimma:voice-cancel'),
  voiceKeepalive: () => invoke<void>('stimma:voice-keepalive'),

  // ---- updater -------------------------------------------------------------
  checkForUpdate: async () => {
    const info = await invoke<{ version: string; body?: string; date?: string } | null>(
      'stimma:updater-check',
    )
    if (!info) return null
    return {
      version: info.version,
      body: info.body,
      date: info.date,
      download: () => invoke<void>('stimma:updater-download'),
      install: () => invoke<void>('stimma:updater-install'),
      downloadAndInstall: () => invoke<void>('stimma:updater-download-and-install'),
      close: () => invoke<void>('stimma:updater-close'),
    }
  },

  // ---- tablet --------------------------------------------------------------
  onTabletInput: async (callback: (payload: unknown) => void) => {
    // Chromium delivers pen pressure/tilt through PointerEvents natively, so
    // there is no separate native tablet stream in the Electron shell. Keep
    // the contract: resolve a no-op unsubscriber.
    void callback
    return () => {}
  },
}

let voiceSessionUnsubscribe: (() => void) | null = null
function replaceVoiceSessionListener(onEvent: (ev: unknown) => void): void {
  voiceSessionUnsubscribe?.()
  voiceSessionUnsubscribe = subscribeStream('stimma:voice-transcript-event', onEvent)
}

contextBridge.exposeInMainWorld('stimmaDesktop', stimmaDesktop)

// webUtils is imported so future file-drop paths can resolve File → path
// without widening the bridge; unused today.
void webUtils
