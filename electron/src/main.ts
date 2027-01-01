/**
 * Stimma Electron main process.
 *
 * Boot order matters: identity (bundle id + sandbox) is resolved and
 * userData is pointed inside the sandbox BEFORE app.ready, so the Chromium
 * profile, single-instance scope, and all storage share the sandbox
 * lifecycle (delete the sandbox → next launch is a fresh profile).
 */

import { app, session } from 'electron'
import path from 'node:path'
import fs from 'node:fs'
import { APP_ORIGIN, installAppProtocolHandler, registerAppScheme } from './appProtocol'
import { shutdownBackend, startBackend } from './backend'
import { initHelper, shutdownHelper } from './helper'
import { prepareLegacyStorageImport } from './legacyStorage'
import { readPackagedMetadata, resolveIdentity } from './identity'
import { loadGrantedFolders } from './exportDestinations'
import { registerIpcHandlers } from './ipc'
import { initDevices, startCachedDeviceConnection, setConnectionStateListener } from './devices'
import { clearDragCacheSync } from './dragCache'
import { runElectronPrivacySweepOnce } from './privacySweep'
import { startProxy, stopProxy } from './proxy'
import { initLog, log } from './log'
import { installApplicationMenu } from './menu'
import { preparePythonRuntime, removeObsoleteRuntimeArchives } from './pythonRuntime'
import { WindowRegistry } from './registry'
import { installTray } from './tray'
import { initWindowState } from './windowState'
import {
  broadcastConnectionState,
  installAppLifecycle,
  restoreWindows,
  setWindowEnvironment,
  setWindowRegistry,
  setWindowTitlePrefix,
  showAllWindows,
} from './windows'

// Packaged bundle id is stamped into package.json by the build (electron-
// builder extraMetadata) and must be read at runtime (see readPackagedMetadata).
if (process.argv.includes('--stimma-render-worker')) {
  require(path.join(__dirname, 'render-worker.cjs'))
} else {
  startShell()
}

function startShell() {
const pkg = readPackagedMetadata(app.getAppPath())
const PACKAGED_BUNDLE_ID = pkg.stimmaBundleId || 'ai.stimma.stimma.debug'
const PACKAGED_DISTRIBUTION = pkg.stimmaDistribution

// Chromium does not recognize several Linux compositors and otherwise falls
// back to basic_text, which cannot securely persist remote sessions. Preserve
// explicit choices and KDE's native KWallet selection.
if (process.platform === 'linux' && !app.commandLine.hasSwitch('password-store') &&
    !/kde/i.test(process.env.XDG_CURRENT_DESKTOP || process.env.DESKTOP_SESSION || '')) {
  app.commandLine.appendSwitch('password-store', 'gnome-libsecret')
}

const identity = resolveIdentity(PACKAGED_BUNDLE_ID, PACKAGED_DISTRIBUTION)

// The Chromium profile lives inside the sandbox data dir. All windows share
// the default session (one sandbox = one session; profile windows do NOT get
// separate partitions — localStorage keys are profile-namespaced app-side).
app.setPath('userData', path.join(identity.dataDir, 'chromium'))

initLog(identity.dataDir)
log.info('stimma', `Starting Electron shell (bundle=${identity.bundleId}, sandbox=${identity.sandbox}, dev=${identity.dev}, distribution=${identity.distribution})`)

// The NSIS installer invokes the freshly installed executable in this hidden
// mode so Python extraction is part of installation rather than first launch.
// Keep the normal startup path as a fallback for portable/developer installs.
if (process.argv.includes('--prepare-python-runtime')) {
  void app.whenReady().then(async () => {
    try {
      const runtime = await preparePythonRuntime(identity)
      if (!runtime) throw new Error('Packaged Python runtime archive not found')
      await removeObsoleteRuntimeArchives()
      log.info('python-runtime', `Installer preparation complete: ${runtime}`)
      app.exit(0)
    } catch (error) {
      log.error('python-runtime', `Installer preparation failed: ${String(error)}`)
      app.exit(1)
    }
  })
// One app instance per sandbox (the lock is scoped by userData).
} else if (!app.requestSingleInstanceLock()) {
  log.info('stimma', 'Another instance owns this sandbox; focusing it and exiting.')
  app.exit(0)
} else {
  // This is a local installation descriptor, not a network renderer registry.
  // Retain it after shell exit so a standalone backend can reuse the runtime.
  fs.mkdirSync(identity.dataDir, {recursive:true})
  const descriptor = path.join(identity.dataDir, 'render-worker.json')
  fs.writeFileSync(descriptor + '.tmp', JSON.stringify({
    command: [app.isPackaged && process.platform === 'linux' && process.env.APPIMAGE ? process.env.APPIMAGE : process.execPath, ...(app.isPackaged ? [] : [app.getAppPath()]), '--stimma-render-worker'],
    chromium: process.versions.chrome,
  }), {mode:0o600})
  fs.renameSync(descriptor + '.tmp', descriptor)
  app.on('second-instance', () => {
    showAllWindows()
  })

  setWindowEnvironment(
    identity.dev
      // 127.0.0.1 (not localhost): the backend's CORS allowlist admits
      // http://127.0.0.1:<any port> for dev sandboxes.
      ? { devUrl: `http://127.0.0.1:${identity.devFrontendPort}`, appOrigin: null }
      : { devUrl: null, appOrigin: APP_ORIGIN },
  )
  if (!identity.dev) registerAppScheme()

  setWindowRegistry(new WindowRegistry(identity.dataDir))
  installAppLifecycle()
  initHelper(identity)
  loadGrantedFolders(identity.dataDir)
  registerIpcHandlers()

  // Independent: setProxyTarget only records where to forward, so the
  // backend may report its port before the listener is bound. Backend spawn
  // is the long pole in startup and must not wait on anything.
  initDevices(identity.dataDir)
  // The renderer renders connection state as ordinary app state, so main
  // pushes every transition rather than the renderer polling for it.
  setConnectionStateListener((connState) => broadcastConnectionState(connState))

  void startProxy(identity.dataDir).catch((e) => log.error('proxy', `Failed to start: ${e}`))
  void startBackend(identity, app.getVersion()).catch((error) => {
    log.error('python-runtime', `Unable to prepare or start backend: ${String(error)}`)
    app.quit()
  })

  app.on('before-quit', () => {
    shutdownBackend()
  })
  app.on('will-quit', () => {
    clearDragCacheSync(app.getPath('temp'))
    shutdownHelper()
    stopProxy()
  })

  // Terminal signals become a genuine quit so quit hooks run — including
  // electron-updater's apply-on-quit (a raw exit would strand a staged
  // update) and the helper shutdown above.
  process.on('SIGTERM', () => app.quit())
  process.on('SIGINT', () => app.quit())

  if (pkg.productName) setWindowTitlePrefix(pkg.productName)

  void app.whenReady().then(async () => {
    startCachedDeviceConnection()
    if (!identity.dev) {
      installAppProtocolHandler(path.join(process.resourcesPath, 'frontend'))
    }
    installApplicationMenu(identity.dev, identity.dataDir)
    installTray(pkg.productName || 'Stimma')
    initWindowState(identity.dataDir)
    // WKWebView localStorage import must be resolved before the first window
    // loads: its preload injects the dump ahead of any page script.
    try {
      await prepareLegacyStorageImport(identity)
    } catch (e) {
      log.warn('legacy-storage', `Import preparation failed: ${e}`)
    }
    // One-time upgrade privacy sweep: evict pre-Phase-2 Chromium HTTP disk
    // cache bytes and any stale `<temp>/stimma-drag/` files before the first
    // window loads, gated by `privacy-sweep-v1.json` in `userData`. Preserves
    // cookies, localStorage, auth/PIN session state, and the surgical
    // `media-cache` (reconciled via the backend's `deletion_epoch`).
    try {
      const sweep = await runElectronPrivacySweepOnce({
        userDataDir: app.getPath('userData'),
        tempDir: app.getPath('temp'),
        sessions: [session.defaultSession],
        fromPartition: (partition) => session.fromPartition(partition),
        fromPath: (partitionPath) => session.fromPath(partitionPath),
      })
      if (!sweep.alreadyCompleted) {
        log.info(
          'stimma',
          `Completed one-time Electron privacy sweep (sessions=${sweep.clearedSessions}, dragCache=${sweep.clearedDragCache})`,
        )
      }
    } catch (e) {
      log.warn('stimma', `Failed to run one-time Electron privacy sweep: ${e}`)
    }
    restoreWindows()
    log.info('stimma', 'Windows restored')
  })
}

}
