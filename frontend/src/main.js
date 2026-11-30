import { createApp } from 'vue'
import { initApiConfig, isDesktop, setStartupStatusCallback, startedWithUnreachableDevice } from './apiConfig'
import { initConsoleBridge, installVueConsoleHandlers } from './consoleBridge'
// Import useProfile early to set up the global fetch interceptor before any API calls
import './composables/useProfile'
import { getCurrentDbGuid, getCurrentDeletionEpoch, getCurrentProfileId, initializeCurrentProfile, initWindowProfile } from './composables/useProfile'
import { invalidateSettingsSnapshots, readSettings } from './composables/useBootstrapSnapshot'
import { mediaCacheCoordinator, registerMediaCacheServiceWorker } from './composables/useMediaCacheSync'
import router from './router'
import App from './App.vue'
import './style.css'
import { installTextSelectionPolicy } from './utils/textSelection'
import { installLongPressContextMenu } from './utils/longPress'
import { installSheetBackdropObserver } from './composables/useContextMenuPosition'
import { installSheetSwipeDismiss } from './composables/useSheetSwipe'

initConsoleBridge()
installTextSelectionPolicy()
installLongPressContextMenu()
installSheetBackdropObserver()
installSheetSwipeDismiss()

// Show loading screen for Tauri mode
function showLoadingScreen() {
  const appDiv = document.getElementById('app')
  appDiv.replaceChildren()

  const screen = document.createElement('div')
  screen.className = 'startup-screen'

  const dragRegion = document.createElement('div')
  dragRegion.className = 'startup-drag-region'
  dragRegion.setAttribute('data-window-drag-region', '')

  const logo = document.createElement('img')
  logo.className = 'startup-logo'
  logo.src = '/logo.svg'
  logo.alt = 'Stimma'

  screen.append(dragRegion, logo)
  appDiv.appendChild(screen)
}

function updateLoadingStatus(message) {
  const screen = document.querySelector('.startup-screen')
  if (!screen || !message) return

  let status = document.getElementById('startup-status')
  if (!status) {
    status = document.createElement('p')
    status.id = 'startup-status'
    status.className = 'absolute left-6 right-6 top-[calc(50%+58px)] text-center text-sm text-content-tertiary'
    screen.appendChild(status)
  }
  status.textContent = message
}

function showError(message) {
  const appDiv = document.getElementById('app')
  appDiv.innerHTML = `
    <div style="
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      height: 100vh;
      background: var(--color-base, #0b0e14);
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    ">
      <div style="
        width: 320px;
        background: #27272a;
        border: 1px solid #3f3f46;
        border-radius: 8px;
        padding: 24px;
        text-align: center;
      ">
        <div style="
          width: 64px;
          height: 64px;
          margin: 0 auto 16px;
          border-radius: 50%;
          background: rgba(239, 68, 68, 0.2);
          display: flex;
          align-items: center;
          justify-content: center;
        ">
          <svg style="width: 32px; height: 32px; color: #f87171;" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M12 9v3.75m-9.303 3.376c-.866 1.5.217 3.374 1.948 3.374h14.71c1.73 0 2.813-1.874 1.948-3.374L13.949 3.378c-.866-1.5-3.032-1.5-3.898 0L2.697 16.126ZM12 15.75h.007v.008H12v-.008Z" />
          </svg>
        </div>
        <h1 style="
          font-size: 20px;
          font-weight: 600;
          color: #f4f4f5;
          margin: 0 0 8px 0;
        ">Stimma failed to start</h1>
        <p style="
          font-size: 14px;
          color: #a1a1aa;
          margin: 0;
        ">${message}</p>
      </div>
    </div>
  `
}

// Show loading screen in Tauri mode
if (isDesktop()) {
  showLoadingScreen()
  setStartupStatusCallback(updateLoadingStatus)
}

// Resolve the profile roster before mounting. Settings almost always belong
// to the profile this window used last, so request them alongside the roster
// instead of one round trip later; App reads them from the shared snapshot.
// A guess that is refused (locked profile) is never stored, and one for a
// profile the roster no longer selects is discarded.
async function bootstrapProfile() {
  await initWindowProfile()
  const guess = getCurrentProfileId()
  if (guess) readSettings(guess).catch(() => {})
  const profileId = await initializeCurrentProfile()
  if (guess && guess !== profileId) invalidateSettingsSnapshots(profileId)
  const dbGuid = getCurrentDbGuid()
  const deletionEpoch = getCurrentDeletionEpoch()
  if (dbGuid && typeof deletionEpoch === 'number') {
    void mediaCacheCoordinator.reconcileDeletionEpoch(dbGuid, deletionEpoch)
  }
}

// Initialize API config (handles Tauri port detection) before mounting
initApiConfig().then(() => {
  registerMediaCacheServiceWorker()
  // Profiles live on the active device. If it is unreachable there is nothing
  // to resolve them against — mount anyway so ConnectionScreen can explain
  // the situation and offer another server.
  if (startedWithUnreachableDevice()) return null
  return bootstrapProfile()
}).then(() => {
  const app = createApp(App)
  app.use(router)

  installVueConsoleHandlers(app)

  // Directive to disable WebKit autocorrect/autocapitalize/spellcheck on inputs
  app.directive('no-autocorrect', {
    mounted(el) {
      el.setAttribute('autocorrect', 'off')
      el.setAttribute('autocapitalize', 'off')
      el.spellcheck = false
    }
  })

  app.mount('#app')
}).catch((error) => {
  console.error('Failed to initialize API config:', error)
  const errorMessage = error?.message || (typeof error === 'string' ? error : JSON.stringify(error))
  showError(errorMessage)
})
