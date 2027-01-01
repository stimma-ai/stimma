/**
 * Shell-neutral desktop bridge.
 *
 * Everything the frontend needs from the native desktop shell goes through
 * this interface. Electron implements it in its preload bridge; native mobile
 * shells and the plain browser have their own adapters.
 * Application code uses this interface rather than native IPC globals.
 */

export type DesktopKind = 'electron' | 'ios' | 'android' | 'browser'

/** Progress events streamed while the voice model downloads. */
export type VoiceDownloadEvent =
  | { type: 'progress'; downloaded: number; total?: number | null }
  | { type: 'done' }
  | { type: 'error'; message: string }

/** Interim transcript events streamed while recording. */
export type VoiceTranscriptEvent =
  | { type: 'partial'; text: string }
  | { type: 'error'; message: string }

/**
 * A staged application update. Mirrors the Tauri updater resource shape so
 * the updater flow is shell-agnostic; the Electron implementation adapts
 * electron-updater to the same contract.
 */
export interface DesktopUpdate {
  version: string
  body?: string
  date?: string
  download: (onEvent?: (progress: unknown) => void) => Promise<void>
  install: () => Promise<void>
  downloadAndInstall: (onEvent?: (progress: unknown) => void) => Promise<void>
  close: () => Promise<void>
}

export interface DirectoryPickerOptions {
  title?: string
  defaultPath?: string
}

export interface SaveFilePickerOptions {
  title?: string
  /** Folder the panel opens in. */
  directory?: string
  /** Prefilled file name. */
  filename?: string
}

/** A file location chosen in the native Save panel. */
export interface PickedSaveFile {
  path: string
  /** The folder containing `path`. */
  folder: string
}

/** Standard per-user folders an export can start in. */
export type KnownFolder = 'pictures' | 'videos' | 'music' | 'documents' | 'downloads'

export type ConnectionState = 'connecting' | 'ready' | 'unreachable'

export interface DeviceRoute {
  kind: 'lan' | 'tailscale'
  host: string
  port: number
}

export interface DeviceRecord {
  deviceId: string
  name: string
  platform: string
  /** In the account roster at all — i.e. this computer was offered. */
  serving: boolean
  /** Up right now, per the account's push channel. */
  online?: boolean
  channel?: string | null
  sandbox?: string | null
  routes: DeviceRoute[]
  certFingerprint: string | null
  lastSeenAt?: string
}

/** What this physical computer reports about itself. */
export interface LocalDeviceStatus {
  deviceId?: string
  deviceName?: string
  platform?: string
  channel?: string | null
  sandbox?: string | null
  serving: boolean
  port?: number
  routes?: DeviceRoute[]
  certFingerprint?: string | null
  servingError?: string | null
}

/**
 * Result of an auth request routed to this install's own backend. Status is
 * passed through, not thrown: the caller reads it (403 in privacy lockdown,
 * 401 on an expired session).
 */
export interface LocalAuthResponse {
  ok: boolean
  status: number
  data: unknown
}

export interface MultiDeviceState {
  activeDeviceId: string
  connectionState: ConnectionState
  devices: DeviceRecord[]
  localDeviceId: string
}

export interface DesktopBridge {
  readonly kind: DesktopKind

  // ---- app / backend -------------------------------------------------------
  /** Backend HTTP port from the native supervisor. Rejects outside desktop. */
  getBackendPort(): Promise<number>
  /** Packaged application version (not the frontend bundle version). */
  getAppVersion(): Promise<string>
  /** Relaunch the application (updater apply, dev tools). */
  relaunch(): Promise<void>
  /** Forward a webview console line into the native app log. Fire-and-forget. */
  log(level: string, message: string): Promise<void>

  // ---- multi-device --------------------------------------------------------
  /** Active device, connection state, and the cached device list. */
  mdGetState(): Promise<MultiDeviceState>
  /** Re-read the account device registry (via the local backend). */
  mdRefreshDevices(): Promise<DeviceRecord[]>
  /**
   * This physical computer's multi-device state, never the active device's.
   * Serving and naming are properties of the machine you are sitting at, so
   * they must not travel through the proxy to whichever device the window is
   * driving.
   */
  mdLocalStatus(): Promise<LocalDeviceStatus>
  /** Offer, or stop offering, this computer. Returns the new local status. */
  mdSetLocalServing(enabled: boolean): Promise<LocalDeviceStatus>
  /** Rename this computer. Returns the new local status. */
  mdRenameLocal(name: string): Promise<LocalDeviceStatus>
  /** Housekeeping removal of a row from the account roster. */
  mdForgetDevice(deviceId: string): Promise<void>
  /**
   * Account sign-in/out for THIS install, never the device the window is
   * driving. Sent through the API base on a satellite these would sign the
   * remote server's account in or out. Restricted to `/auth/*` paths.
   */
  authLocal(method: 'GET' | 'POST', path: string, body?: unknown): Promise<LocalAuthResponse>
  /** Switch the window to a device; main reloads the window on success. */
  mdSetActiveDevice(deviceId: string): Promise<ConnectionState>
  /** Explicit fallback from the unreachable screen. Never automatic. */
  mdUseLocalServer(): Promise<ConnectionState>
  /** Retry the current device now. */
  mdRetry(): Promise<ConnectionState>
  /** Subscribe to connection transitions; returns an unsubscribe function. */
  mdOnConnectionState(onEvent: (state: ConnectionState) => void): () => void

  // ---- windows / profiles --------------------------------------------------
  /** Profile this window is pinned to, or null for the bootstrap window. */
  getWindowProfile(): Promise<string | null>
  /** Record which profile this window resolved to (restore + focus target). */
  reportWindowProfile(profileId: string): Promise<void>
  /** Focus the profile's window if open, otherwise open a new one. */
  openProfileWindow(profileId: string): Promise<void>
  /**
   * Close this window because its profile was deleted. Resolves false when it
   * is the last window — the caller switches profile in place instead.
   */
  closeDeletedProfileWindow(): Promise<boolean>
  /** Close the current window (browser-style close semantics apply natively). */
  closeCurrentWindow(): Promise<void>
  /** Set the current window's title. */
  setWindowTitle(title: string): Promise<void>
  /**
   * Keep the screen awake for this window where the standard wake lock can't
   * reach the OS (Hyprland). A no-op everywhere else.
   */
  setKeepScreenAwake(active: boolean): Promise<void>
  /** Resize the current window (dev tooling). */
  setWindowSize(width: number, height: number): Promise<void>
  /** Show, unminimize, and focus the current window. */
  focusCurrentWindow(): Promise<void>

  // ---- shell ---------------------------------------------------------------
  /** Open an external URL in the default browser. */
  openExternal(url: string): Promise<void>
  /**
   * Open an auth URL in the default browser via the hardened native path
   * (validates http/https; avoids AppImage xdg-open environment leakage).
   */
  openAuthUrl(url: string): Promise<void>
  /** Open a filesystem path with the OS default handler. */
  openPath(path: string): Promise<void>
  /** Reveal a file in Finder/Explorer/file manager. */
  revealItemInDir(path: string): Promise<void>

  // ---- clipboard -----------------------------------------------------------
  writeClipboardText(text: string): Promise<void>

  // ---- dialogs -------------------------------------------------------------
  /** Native directory picker. Resolves null when cancelled or unsupported. */
  pickDirectory(options?: DirectoryPickerOptions): Promise<string | null>

  // ---- export destinations --------------------------------------------------
  /**
   * Native Save panel. Resolves the chosen location, or null when cancelled or
   * unsupported. The shell grants write access to exactly that file.
   */
  pickSaveFile(options?: SaveFilePickerOptions): Promise<PickedSaveFile | null>
  /**
   * Native folder picker for export output. Resolves null when cancelled or
   * unsupported. The shell grants write access inside the chosen folder, and
   * remembers it after a restart.
   */
  pickExportFolder(options?: DirectoryPickerOptions): Promise<string | null>
  /** Whether a folder picked earlier still exists and can be written to. */
  canUseExportFolder(folder: string): Promise<boolean>
  /** Write bytes to a path returned by pickSaveFile, replacing any file there. */
  writeExportFile(path: string, data: Uint8Array): Promise<void>
  /**
   * Write bytes to `relativePath` inside a folder from pickExportFolder (or a
   * folder made by makeExportFolder). Missing parent folders are created and
   * an existing file is never replaced: the name gets " (N)" instead.
   * Resolves the written path.
   */
  writeExportFileIn(folder: string, relativePath: string, data: Uint8Array): Promise<string>
  /** Create a new folder named `name` inside `parent`, uniquified with " (N)". Resolves its path. */
  makeExportFolder(parent: string, name: string): Promise<string>
  /** Path of a standard per-user folder, or null when unknown. */
  knownFolder(kind: KnownFolder): Promise<string | null>

  // ---- downloads -----------------------------------------------------------
  /**
   * Write bytes into the user's Downloads folder, uniquifying the filename if
   * it already exists. Resolves the written path on desktop shells, true where
   * the shell hands the file off without a path (phone share sheet, browser
   * download), and false on failure.
   */
  saveToDownloads(filename: string, data: Uint8Array): Promise<string | boolean>

  // ---- print ---------------------------------------------------------------
  /** Native print dialog for the current webview. */
  print(): Promise<void>

  // ---- drag-out ------------------------------------------------------------
  /**
   * Begin a native OS file drag. Must be called synchronously within the
   * originating mouse gesture — never await anything first.
   */
  startNativeDrag(items: string[], previewImage?: string): Promise<void>
  /**
   * Splice prepared metadata into a media file copy (byte-level, no
   * re-encode). Resolves the path of the embedded snapshot, or null.
   */
  /** Store a remote file in a local temporary directory for reveal/drag. */
  cacheRemoteFile(filename: string, data: Uint8Array, expectedGeneration?: number): Promise<string | null>
  /** Read the main-process drag-cache generation counter. */
  getDragCacheGeneration(): Promise<number>
  /** Wipe all cached remote drag files in `<temp>/stimma-drag/`. */
  clearDragCache(): Promise<void>
  /** Remove specific cached drag files inside `<temp>/stimma-drag/`. */
  evictDragCachePaths(paths: string[]): Promise<number>
  /** Subscribe to notifications that the shared drag cache directory was wiped. */
  onDragCacheCleared(callback: () => void): () => void
  embedMetadata(req: unknown): Promise<string | null>
  /**
   * Current physical shift-key state, readable mid-drag (WKWebView does not
   * populate modifiers on DOM drag events). Non-macOS shells return false.
   */
  isShiftKeyDown(): Promise<boolean>

  // ---- surgical media cache ------------------------------------------------
  /** Surgically evict cached media entries for `hashes` under `dbGuid`. */
  evictMediaCacheHashes(dbGuid: string, hashes: string[]): Promise<number>
  /** Invalidate pending upstream media cache writes for `dbGuid` without clearing cached entries. */
  invalidateMediaCacheWrites(dbGuid: string): Promise<void>
  /** List all locally cached `file_hash` values for `dbGuid`. */
  listMediaCacheHashes(dbGuid: string): Promise<string[]>
  /** Clear cached media for one `dbGuid`, or all profiles when omitted. */
  clearMediaCache(dbGuid?: string): Promise<void>
  /** Sync profile PIN protection states with the proxy media cache. */
  syncMediaCacheProfileStates(states: Array<{ dbGuid: string; hasPin: boolean }>): Promise<void>

  // ---- voice ---------------------------------------------------------------
  /** Whether the dictation model is downloaded and ready. */
  voiceModelStatus(): Promise<boolean>
  voiceDownloadModel(onEvent: (ev: VoiceDownloadEvent) => void): Promise<void>
  voiceStart(onEvent: (ev: VoiceTranscriptEvent) => void): Promise<void>
  /** Stop recording and resolve the final cleaned transcript. */
  voiceStop(): Promise<string>
  voiceCancel(): Promise<void>
  voiceKeepalive(): Promise<void>

  // ---- updater -------------------------------------------------------------
  /** Check the update feed. Resolves null when up to date or unsupported. */
  checkForUpdate(): Promise<DesktopUpdate | null>

  // ---- tablet --------------------------------------------------------------
  /**
   * Subscribe to native stylus events (pressure/tilt/proximity). Resolves an
   * unsubscribe function. Shells without a native tablet stream resolve a
   * no-op unsubscriber and never call back.
   */
  onTabletInput(callback: (payload: unknown) => void): Promise<() => void>
}
