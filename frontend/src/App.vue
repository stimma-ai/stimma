<template>
  <!-- Keep the native startup screen in place until startup routing is resolved. -->
  <div v-if="startupPending" class="startup-screen">
    <div class="startup-drag-region" data-window-drag-region />
    <img class="startup-logo" src="/logo.svg" alt="Stimma" />
  </div>

  <template v-else>
    <!-- Profile-owned overlays must unmount too: teleports escape the shell. -->
    <template v-if="!isLocked && !showConnectionScreen">
    <!-- Toast notifications -->
    <ToastContainer />
    <div v-if="mobileRecoveryVisible && !showConnectionScreen" class="fixed inset-x-0 top-0 pt-safe z-toast flex justify-center pointer-events-none" role="status">
      <span class="rounded-md bg-surface-overlay px-3 py-2 text-xs text-content-secondary shadow-lg">{{ mobileRecoveryStatus === 'unavailable' ? 'Can’t reach the server. Retrying…' : 'Reconnecting…' }}</span>
    </div>

    <!-- Image/generation details popup (global, opened via useMediaDetailsModal) -->
    <MediaDetailsModal />
    <!-- Share link dialog (global, opened via useShareDialog) -->
    <ShareDialog />
    <!-- Element rename / set cover (global, opened via elementActions) -->
    <ElementDialogs />

    <ReadinessPanel />

    <FirstRunTour />

    <FoldersCoachmark />

    <BalanceCelebrationModal />

    <!-- In-app folder picker (global, opened via pickDirectory) -->
    <DirectoryPickerModal />

    <FeedbackRoot />
    </template>

  <!-- Mobile retains this workspace through routine transport interruptions.
       Cold connections and device changes still go through the connection gate;
       desktop keeps its existing reload-based recovery. -->
  <ConnectionScreen v-if="showConnectionScreen" />

  <!-- Fail-closed startup gate when profile lock status could not be verified -->
  <div v-else-if="pinStatusUnknown" class="fixed inset-0 z-top bg-surface-overlay" data-pin-status-unknown>
    <div class="absolute top-0 left-0 right-0 h-14" data-window-drag-region />
    <div class="flex h-full items-center justify-center px-6 pt-safe pb-safe">
      <div class="flex w-full max-w-sm flex-col items-center gap-4 text-center">
        <img src="/logo.svg" alt="" class="w-12 h-12 sm:w-14 sm:h-14" />
        <div>
          <h1 class="font-brand text-[22px] sm:text-[26px] font-semibold tracking-[-0.01em] text-content">Couldn’t verify profile lock</h1>
          <p class="text-sm text-content-tertiary mt-1.5" role="status">Could not reach the server to check whether this profile requires a PIN.</p>
        </div>
        <button
          type="button"
          class="lock-unlock max-w-[200px]"
          :disabled="retryingPinCheck"
          @click="retryStartupPinCheck"
        >
          <Spinner v-if="retryingPinCheck" size="sm" hue="border-t-white" />
          <span v-else>Retry</span>
        </button>
      </div>
    </div>
  </div>

  <!-- Full-screen lock screen when PIN is required -->
  <div v-else-if="isLocked" class="fixed inset-0 z-top bg-surface-overlay">
    <!-- Draggable title bar region. The centered content panel below is
         z-[1] and spans the whole screen, so anything that must stay
         clickable up here has to sit above it. -->
    <div class="absolute top-0 left-0 right-0 h-14 z-[1]" data-window-drag-region />
    <!-- Profile switcher in top-right corner -->
    <div class="absolute top-4 right-4 z-[2]">
      <div class="relative lock-screen-profile-dropdown">
        <!-- Ghost trigger matching the main app top bar's profile switcher. -->
        <button
          @click="toggleLockScreenProfileDropdown"
          class="flex items-center gap-1.5 h-7 px-2 rounded-md text-[13px] text-content-secondary transition-colors cursor-pointer hover:text-content hover:bg-overlay-subtle"
          title="Switch profile"
        >
          <span class="max-w-[140px] truncate">{{ lockedProfileName }}</span>
          <svg class="w-3 h-3 flex-shrink-0" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
            <path stroke-linecap="round" stroke-linejoin="round" d="m19.5 8.25-7.5 7.5-7.5-7.5" />
          </svg>
        </button>

        <transition name="menu">
          <div
            v-if="lockScreenProfileDropdownOpen"
            class="absolute top-[calc(100%+0.5rem)] right-0 bg-surface border border-edge-subtle rounded-lg shadow-[0_8px_16px_rgba(0,0,0,0.5)] z-menu min-w-[220px] overflow-hidden"
          >
            <div class="py-1">
              <div
                v-for="profile in profiles"
                :key="profile.id"
                class="w-full px-3 py-2 text-left text-xs transition-colors flex items-center gap-2 cursor-pointer"
                :class="profile.id === currentProfileId ? 'bg-accent/10 text-content' : 'text-content-secondary hover:bg-overlay-subtle hover:text-content'"
                @click="switchToProfileFromLockScreen(profile)"
              >
                <svg v-if="profile.id === currentProfileId" class="w-4 h-4 text-accent-hi flex-shrink-0" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
                  <path stroke-linecap="round" stroke-linejoin="round" d="m4.5 12.75 6 6 9-13.5" />
                </svg>
                <span v-else class="w-4 h-4 flex-shrink-0"></span>
                <span class="truncate flex-1">{{ profile.name }}</span>
                <svg v-if="profile.has_pin" class="w-3.5 h-3.5 text-content-muted flex-shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
                  <path stroke-linecap="round" stroke-linejoin="round" d="M16.5 10.5V6.75a4.5 4.5 0 1 0-9 0v3.75m-.75 11.25h10.5a2.25 2.25 0 0 0 2.25-2.25v-6.75a2.25 2.25 0 0 0-2.25-2.25H6.75a2.25 2.25 0 0 0-2.25 2.25v6.75a2.25 2.25 0 0 0 2.25 2.25Z" />
                </svg>
              </div>
            </div>
          </div>
        </transition>
      </div>
    </div>

    <!-- Centered lock content -->
    <!-- Phones anchor the stack near the top so the keypad sits mid-screen,
         not down at the home indicator; desktop windows stay centered. -->
    <div class="relative z-[1] h-full px-6" :style="{ paddingTop: `calc(var(--safe-top) + ${isCompact ? '5.5rem' : '4rem'})`, paddingBottom: 'calc(var(--safe-bottom) + 1.5rem)' }">
      <FitToSpace :align="isCompact ? 'top' : 'center'">
      <div class="flex flex-col items-center gap-5 sm:gap-6">
        <img src="/logo.svg" alt="" class="w-12 h-12 sm:w-14 sm:h-14" />

        <!-- Greeting -->
        <div class="text-center">
          <h1 class="font-brand text-[22px] sm:text-[26px] font-semibold tracking-[-0.01em] text-content">Welcome back, {{ lockedProfileName }}</h1>
          <p class="text-sm text-content-tertiary mt-1.5">Enter your PIN to unlock this profile</p>
        </div>

        <!-- Hidden real input keeps keyboard entry, focus management and paste working.
             On compact the on-screen keypad is the input; inputmode=none stops the
             soft keyboard from covering it. -->
        <input
          ref="lockScreenPinInput"
          v-model="lockScreenPin"
          type="password"
          :inputmode="isCompact ? 'none' : 'numeric'"
          pattern="[0-9]*"
          maxlength="20"
          autocomplete="off"
          aria-label="PIN"
          class="lock-pin-input"
        />

        <!-- PIN field: shaped like the app's text inputs, one bullet per digit.
             Clicking it focuses the hidden input for keyboard entry. -->
        <div class="flex flex-col items-center gap-3 w-full max-w-[280px] sm:max-w-[252px]">
          <div
            class="lock-field"
            :class="{ 'lock-field-filled': lockScreenPin, 'lock-field-error': lockScreenShake }"
            @click="lockScreenPinInput?.focus()"
          >
            <span v-if="!lockScreenPin" class="lock-field-placeholder" aria-hidden="true">PIN</span>
            <span v-for="i in lockScreenPin.length" v-else :key="i" class="lock-field-mark" />
          </div>

          <p class="text-sm text-red-400 text-center min-h-[20px] -my-1">{{ lockScreenError }}</p>

          <!-- Keypad -->
          <div class="grid grid-cols-3 gap-2 w-full">
            <button
              v-for="k in ['1','2','3','4','5','6','7','8','9']"
              :key="k"
              type="button"
              class="lock-key"
              :disabled="lockScreenSubmitting"
              @click="lockScreenKey(k)"
            >{{ k }}</button>
            <span />
            <button type="button" class="lock-key" :disabled="lockScreenSubmitting" @click="lockScreenKey('0')">0</button>
            <button type="button" class="lock-key lock-key-ghost" title="Delete" :disabled="lockScreenSubmitting" @click="lockScreenKey('del')">
              <svg class="w-6 h-6" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.8"><path stroke-linecap="round" stroke-linejoin="round" d="M12 9.75 14.25 12m0 0 2.25 2.25M14.25 12l2.25-2.25M14.25 12 12 14.25m-2.58 4.92-6.374-6.375a1.125 1.125 0 0 1 0-1.59L9.42 4.83c.21-.211.497-.33.795-.33H19.5a2.25 2.25 0 0 1 2.25 2.25v10.5a2.25 2.25 0 0 1-2.25 2.25h-9.284c-.298 0-.585-.119-.795-.33Z" /></svg>
            </button>
          </div>

          <button
            type="button"
            class="lock-unlock"
            title="Unlock"
            :disabled="!lockScreenPin || lockScreenSubmitting"
            @click="submitLockScreenPin"
          >
            <Spinner v-if="lockScreenSubmitting" size="sm" hue="border-t-white" />
            <span v-else>Unlock</span>
          </button>
        </div>
      </div>
      </FitToSpace>
    </div>
  </div>

  <!-- No-chrome mode for standalone pages like LLM trace viewer -->
  <div v-else-if="noChrome" class="w-full h-screen overflow-auto bg-base">
    <!-- Draggable title bar region -->
    <div class="sticky top-0 left-0 right-0 h-8 z-50" data-window-drag-region />
    <router-view />
  </div>

  <!-- Compact chrome (phones): header + content + tab bar. DESIGN.md §1.11.
       The sidebar and top bar do not exist here; their contents live in the
       header's account sheet, the Workspace hub, and the Library scope. -->
  <div
    v-else-if="isCompact"
    v-scroll-guard
    class="compact-shell w-full overflow-hidden bg-black relative"
    :class="{ 'is-dragging': drawerDragging }"
    :style="{ '--drawer-x': `${drawerX}px` }"
  >
    <SettingsModal
      :show="settingsOpen"
      :initial-section="settingsSection"
      :start-at-list="settingsStartAtList"
      @close="closeSettings"
    />
    <!-- One track holds the drawer and the app side by side and is the only
         thing that moves: a single transform, so the two can never animate
         apart (two elements each transitioning their own transform drifted on
         iOS WebKit). The drawer is the desktop sidebar, same zones (library
         links, the working set, footer); it pushes the app aside rather than
         floating over it. The header's menu button and a drag open it; a tap
         on the pushed app or any navigation closes it. -->
    <!-- Roomy (an unfolded foldable, a tablet in the phone shell): the same
         drawer docks beside the app instead of pushing it. Same element,
         same track; only --drawer-x stops moving and the app narrows. Folding
         the phone undocks it on the spot and the drawer is back. -->
    <div class="compact-track absolute inset-y-0 left-0 flex" :class="{ 'is-docked': sidebarDocked, 'is-docked-medium': sidebarDocked && viewportWidth === 'medium' }">
      <NavigationSidebar
        :is-open="sidebarOpen || sidebarDocked"
        :is-mobile="true"
        @close="closeSidebar"
        @open-settings="openSettings($event)"
        @open-account="sidebarOpen = false; accountSheetOpen = true"
      />
      <!-- The app, pushed aside by the drawer; a tap on it while pushed closes the drawer. -->
      <div
        class="compact-pushed h-full flex flex-col bg-base relative"
        @touchstart.passive="onCompactTouchStart"
        @touchmove="onCompactTouchMove"
        @touchend.passive="onCompactTouchEnd"
        @touchcancel.passive="drawerDragging = false; dragIntent = null"
      >
      <div v-if="sidebarOpen && !sidebarDocked" class="absolute inset-0 z-modal" aria-hidden="true" @click="closeSidebar"></div>
      <!-- v-show, not v-if, under the slideshow: views teleport controls into
           this header, and a remount would strand them in the old element. -->
      <CompactHeader v-if="!compactOverlay" v-show="!slideshowActive && !typingOnRoomyTool" :sidebar-docked="sidebarDocked" :sidebar-dockable="sidebarDockable" @open-settings="openSettings($event)" @open-menu="onCompactMenu" />
      <!-- The header's status-bar inset stays while the header steps aside. -->
      <div v-if="typingOnRoomyTool && !compactOverlay" class="flex-none pt-safe bg-surface" aria-hidden="true"></div>
      <div v-scroll-guard class="flex-1 min-h-0 overflow-hidden flex flex-col relative">
        <router-view v-slot="{ Component, route }">
          <KeepAlive :max="20">
            <component :is="Component" v-if="!isBrowserRoute(route)" :key="getComponentKey(route)" />
          </KeepAlive>
          <KeepAlive :max="12">
            <component :is="Component" v-if="isBrowserRoute(route)" :key="getComponentKey(route)" />
          </KeepAlive>
        </router-view>
        <ChatDock />
      </div>
      </div>
    </div>
    <AccountSheet :show="accountSheetOpen" @close="accountSheetOpen = false" @open-settings="(s) => { accountSheetOpen = false; openSettings(s) }" />
  </div>

  <!-- Normal app with sidebar and topbar -->
  <div v-else v-scroll-guard class="relative w-full h-screen flex overflow-hidden bg-base">
    <!-- Sidebar - fixed on wide screens, overlay on narrow -->
    <NavigationSidebar
      :is-open="sidebarOpen"
      :is-mobile="isMobile"
      :collapsed="sidebarFocusCollapsed"
      :peeking="sidebarPeeking"
      @close="closeSidebar"
      @open-settings="openSettings($event)"
    />

    <!-- Settings Modal -->
    <SettingsModal
      :show="settingsOpen"
      :initial-section="settingsSection"
      @close="closeSettings"
    />

    <!-- Main area (header + content) -->
    <div v-scroll-guard class="flex-1 flex flex-col overflow-hidden">
      <!-- Static top bar -->
      <TopBar
        class="top-bar"
        :sidebar-toggle="focusScreen"
        :sidebar-shown="!sidebarFocusCollapsed"
        :clear-window-controls="isMacShell && sidebarFocusCollapsed"
        @toggle-sidebar="toggleFocusSidebar"
        @open-settings="openSettings($event)"
      />

      <!-- Page content -->
      <div v-scroll-guard class="flex-1 overflow-hidden flex flex-col relative">
        <router-view v-slot="{ Component, route }">
          <!-- Keep views alive to preserve state when navigating between tabs -->
          <!-- Use unique keys so each tool/chat gets its own cached instance -->
          <!-- Browser screens (Assets, Trash, saved views, collections,
               projects) get their own cache, so a run of tool tabs, chats
               and editors can't push them out: each stays a persistent tab. -->
          <KeepAlive :max="20">
            <component :is="Component" v-if="!isBrowserRoute(route)" :key="getComponentKey(route)" />
          </KeepAlive>
          <KeepAlive :max="12">
            <component :is="Component" v-if="isBrowserRoute(route)" :key="getComponentKey(route)" />
          </KeepAlive>
        </router-view>
        <!-- Chats shown small: they follow you across the app -->
        <ChatDock />
      </div>
    </div>
  </div>
  </template>
</template>

<script setup>
import { initPrintReplay } from './imageEditor/stack/printReplayResponder'
import { flowsEnabled, loadFlowsPreference } from './composables/useExperimentalFlows'
import { loadProductionsPreference } from './production/useExperimentalProductions'
import { mobileRecoveryStatus, mobileRecoveryVisible } from './composables/useMobileRecovery.js'

import { useTelemetry } from './composables/useTelemetry'
import { ref, computed, onMounted, onUnmounted, nextTick, provide, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

// Shell scroll guard: overflow-hidden containers can still be displaced by
// native focus scrolling (no scrollbar exists to recover, so the app "breaks"
// and looks shifted/unscrollable). Snap any displacement back immediately.
// Registered as a local directive: v-scroll-guard.
const vScrollGuard = {
  mounted(el) {
    el.__scrollGuard = () => { if (el.scrollTop) el.scrollTop = 0; if (el.scrollLeft) el.scrollLeft = 0 }
    el.addEventListener('scroll', el.__scrollGuard, { passive: true })
  },
  unmounted(el) { el.removeEventListener('scroll', el.__scrollGuard) },
}
import NavigationSidebar from './components/NavigationSidebar.vue'
import FitToSpace from './components/FitToSpace.vue'
import { useViewport } from './composables/useViewport'
import { useLightDismiss } from './composables/useLightDismiss'
import { isDrawerEdgeTouch } from './utils/drawerGesture'
import { makeProfileKey } from './utils/storageKeys'
import { connectionFailure, pinVerificationError } from './utils/proxyFailure'
import { clearCompactTitle } from './composables/useCompactChrome'
import { installCompactNav } from './composables/useCompactNav'
import { installWorkspaceTabRoutes } from './composables/useWorkspaceTabRoutes'
import { installRemoteTabClose } from './composables/useRemoteTabClose'
import CompactHeader from './components/compact/CompactHeader.vue'
import AccountSheet from './components/compact/AccountSheet.vue'
import Spinner from './components/ui/Spinner.vue'
import { useWorkingContext } from './composables/useWorkingContext'
import { belongsToContext, contextRoute, contextSection, projectIdFrom } from './utils/workingContext'
import TopBar from './components/TopBar.vue'
import { carriesMedia, dragPeek, focusSidebarOpen, setFocusSidebarOpen, installDragPeek } from './composables/useSidebarFocus'
import ToastContainer from './components/ToastContainer.vue'
import ChatDock from './components/chat/ChatDock.vue'
import MediaDetailsModal from './components/media/MediaDetailsModal.vue'
import ShareDialog from './components/ShareDialog.vue'
import ElementDialogs from './components/elements/ElementDialogs.vue'
import ReadinessPanel from './components/ReadinessPanel.vue'
import FirstRunTour from './components/FirstRunTour.vue'
import FoldersCoachmark from './components/FoldersCoachmark.vue'
import ConnectionScreen from './components/ConnectionScreen.vue'
import { hasServerOperationInProgress, startServerUpdater, stopServerUpdater } from './composables/useServerUpdater'
import BalanceCelebrationModal from './components/BalanceCelebrationModal.vue'
import DirectoryPickerModal from './components/DirectoryPickerModal.vue'
import SettingsModal from './components/settings/SettingsModal.vue'
import FeedbackRoot from '@stimma/feedback-root'
import { getCurrentProfileId, getCurrentDbGuid } from './composables/useProfile'
import { useProfile, initWindowProfile, reportWindowProfile, openProfileWindow, reloadToProfile } from './composables/useProfile'
import { useAuth } from './composables/useAuth'
import { useReadiness } from './composables/useReadiness'
import { desktop } from './desktop'
import { activateWorkspace } from './utils/workspaceBoot'
import { syncedStorage } from './utils/workspaceStore'
import { useConnectionPresentation } from './composables/useConnectionPresentation'
import { setMobileSlideshowActive } from './desktop/mobileBridge'
import { revealMobileInterface } from './desktop/mobileBridge'
import { useMultiDevice } from './composables/useMultiDevice'
import { requestGlobalSearchFocus } from './composables/useGlobalSearch'
import {
  profileRequiresPin,
  hasCachedPin,
  cachePin,
  clearCachedPin,
  startIdleTracking,
  stopIdleTracking,
} from './composables/usePinLock'
import { getApiBase, isDesktop } from './apiConfig'
import { useSettingsApi } from './composables/useSettingsApi'
import {
  devModeRef,
  isSettingsLoaded,
  setAppModifier,
  setDevMode,
  setGenerationPreviews,
  setAppBranch,
  setTelemetryEnabled,
} from './appConfig'
import { initFeatureFlags } from './composables/useFeatureFlags'
import { useWebSocket } from './composables/useWebSocket'
import { initAccountEvents } from './composables/useAccountEvents'
import { useUnseenActivity } from './composables/useUnseenActivity'
import { runStartupCleanup } from './utils/storageCleanup'
import { setCloudBaseUrl, fetchCloudAccount } from './composables/useCloudAccount'
import { refreshAvailableModels } from './composables/useAvailableModels'
import { useRouteRestore } from './composables/useRouteRestore'
import { resolveDeferredRoute } from './router'
import { useTabNavigation } from './composables/useTabNavigation'
import './composables/useTheme' // applies data-theme at boot
import { useWorkspaceTabs, toolTabRoute, toolRouteTabId, editorTabRoute, editorRouteTabId } from './composables/useWorkspaceTabs'
import { useProjectRoute } from './composables/useProjectRoute'
import { useToasts } from './composables/useToasts'
import { useAppUpdater, markUpdaterOwner } from './composables/useAppUpdater'
import { useReleaseNotes } from './composables/useReleaseNotes'
import { useStimpacksApi } from './composables/useStimpacksApi'
import { makeGlobalKey } from './utils/storageKeys'
import { adoptLegacyAcceptance } from './utils/terms'
import { updateCheckIntervalMs } from './utils/updateCheckSchedule'
import { scheduleMaintenance, markStartupUsable } from './utils/startupMaintenance'
import { startExclusiveLoop } from './utils/exclusiveLoop'
import { setPrivacyLockdownActive, isPrivacyLockdownActive } from './composables/usePrivacyLockdown'

const route = useRoute()
const router = useRouter()
const { currentProfileId, profiles, loadProfiles } = useProfile()
const { isAuthenticated, initAuth } = useAuth()
const { checkStartupReadiness, refreshReadiness } = useReadiness()
const { fetchSettings, updateDeveloperMode } = useSettingsApi()
const { runAutoInstall, checkUpdates: checkStimpackUpdates, updateFromMarketplace, syncMarketplace } = useStimpacksApi()
import { setWildcards, setSegments } from './composables/useWildcards'
const { restoreRoute, setupPersistence } = useRouteRestore()
const { slideshowActive } = useTabNavigation()
watch(slideshowActive, active => { void setMobileSlideshowActive(active) }, { immediate: true })
onUnmounted(() => { void setMobileSlideshowActive(false) })
const {
  allTabs, findNextTab, removeTab,
  reopenLastClosed, getNextTab, getPrevTab
} = useWorkspaceTabs()
const { getLastProjectRoute } = useProjectRoute()
const { addToast } = useToasts()
const {
  updatesEnabled,
  channel: updateChannel,
  policy: updatePolicy,
  loadPreferences: loadUpdatePreferences,
  checkForUpdates,
} = useAppUpdater()
const { initReleaseNotes } = useReleaseNotes()
const sidebarOpen = ref(false)
const accountSheetOpen = ref(false)
const settingsOpen = ref(false)
const settingsSection = ref('folders')
// Compact: an empty section means "the settings list", a named one lands inside it.
const settingsStartAtList = ref(false)
const startupPending = ref(true)

const { connectionState, activeDeviceId, activeDeviceName, init: initMultiDevice } = useMultiDevice()
const { showConnectionScreen } = useConnectionPresentation(connectionState, activeDeviceId, desktop.kind)

function openSettings(section) {
  // No section (the sidebar's gear) = the settings list on compact; desktop
  // ignores startAtList and lands on Folders as it always has.
  settingsStartAtList.value = !section
  settingsSection.value = section || 'folders'
  settingsOpen.value = true
}

function closeSettings() {
  settingsOpen.value = false
  // The readiness panel stays open behind settings so the user can work
  // through both BYOAI steps — recheck what they configured in there.
  void refreshReadiness()
}

// Lock screen state
const isLocked = ref(false)
const pinStatusUnknown = ref(false)
const retryingPinCheck = ref(false)
let persistenceSetup = false
const lockScreenPin = ref('')
const lockScreenError = ref('')
const lockScreenSubmitting = ref(false)
const lockScreenPinInput = ref(null)
const lockScreenProfileDropdownOpen = ref(false)
const lockScreenShake = ref(false)

// A WebView can ignore element.focus() while its native window is inactive.
// Auto-lock commonly happens in exactly that state, so retry after the window
// becomes active instead of leaving keyboard entry dormant until a click.
async function focusLockScreenPinInput() {
  if (!isLocked.value || pinStatusUnknown.value) return
  await nextTick()
  if (isLocked.value && !pinStatusUnknown.value) lockScreenPinInput.value?.focus({ preventScroll: true })
}


// Keyboard PIN entry is handled here, at the window in the capture phase,
// instead of relying on the hidden <input> holding focus. WebViews drop
// element.focus() while the native window is inactive, any click on the
// backdrop blurs the input, and other windows/shortcuts steal focus; each of
// those left the keypad mouse-only. Key events reach the window regardless of
// focus, so this path always works. Digits are appended manually and the
// default is suppressed so a focused input does not also insert them.
function handleLockScreenKeydown(e) {
  if (!isLocked.value || showConnectionScreen.value || pinStatusUnknown.value) return
  if (e.metaKey || e.ctrlKey || e.altKey) return
  if (e.isComposing) return
  const key = e.key
  let handled = true
  if (key === 'Enter') {
    if (lockScreenProfileDropdownOpen.value) handled = false
    else void submitLockScreenPin()
  } else if (key === 'Backspace') {
    lockScreenKey('del')
  } else if (key === 'Escape') {
    if (lockScreenProfileDropdownOpen.value) {
      lockScreenProfileDropdownOpen.value = false
    } else {
      lockScreenError.value = ''
      lockScreenPin.value = ''
    }
  } else if (key.length === 1 && key >= '0' && key <= '9') {
    lockScreenKey(key)
  } else {
    handled = false
  }
  if (handled) {
    e.preventDefault()
    e.stopPropagation()
  }
}

// Pasting a PIN should work without the hidden input focused, too.
function handleLockScreenPaste(e) {
  if (!isLocked.value || showConnectionScreen.value || pinStatusUnknown.value || lockScreenSubmitting.value) return
  const text = e.clipboardData?.getData('text') ?? ''
  const digits = text.replace(/\D/g, '')
  if (!digits) return
  e.preventDefault()
  e.stopPropagation()
  lockScreenError.value = ''
  lockScreenPin.value = (lockScreenPin.value + digits).slice(0, 20)
  void focusLockScreenPinInput()
}

function lockScreenKey(k) {
  if (lockScreenSubmitting.value) return
  lockScreenError.value = ''
  if (k === 'del') lockScreenPin.value = lockScreenPin.value.slice(0, -1)
  else if (lockScreenPin.value.length < 20) lockScreenPin.value += k
  lockScreenPinInput.value?.focus()
}
// Shake the dots whenever a PIN attempt is rejected.
watch(lockScreenError, (err) => {
  if (!err) return
  lockScreenShake.value = true
  setTimeout(() => { lockScreenShake.value = false }, 450)
})

// Clear PIN input when leaving this workspace, but retain it during quiet
// mobile recovery just like other in-progress input. Server PIN checks remain.
watch(showConnectionScreen, (show) => {
  if (show && isLocked.value) {
    lockScreenPin.value = ''
    lockScreenError.value = ''
  } else if (!show && pinStatusUnknown.value && !startupPending.value) {
    void retryStartupPinCheck()
  }
})

function toggleLockScreenProfileDropdown() {
  lockScreenProfileDropdownOpen.value = !lockScreenProfileDropdownOpen.value
}

useLightDismiss({
  isOpen: () => lockScreenProfileDropdownOpen.value,
  inside: () => [],
  insideSelector: '.lock-screen-profile-dropdown',
  close: () => { lockScreenProfileDropdownOpen.value = false },
})

const lockedProfileName = computed(() => {
  const profile = profiles.value.find(p => p.id === currentProfileId.value)
  return profile?.name || ''
})

// Check if current route wants no chrome (sidebar/topbar)
const noChrome = computed(() => route.meta?.noChrome === true)
const workingContext = useWorkingContext()
provide('searchProjectScope', workingContext.activeProject)
const contextTabIds = computed(() => allTabs.value.filter(tab => belongsToContext(tab, workingContext.activeProjectId.value)).map(tab => tab.id))

// Generate a unique component key for each route
// For tools and chats, include the ID so each gets its own cached instance
const BROWSER_ROUTES = new Set(['browse', 'trash', 'saved-view', 'collection-detail'])
function isBrowserRoute(route) {
  const name = typeof route.name === 'string' ? route.name : ''
  return BROWSER_ROUTES.has(name) || name.startsWith('project-')
}

function getComponentKey(route) {
  if (route.name === 'tool') {
    const projectId = route.query.project_id
    // Every tool tab is an instance (?instance is injected by the router
    // guard); the key must include it or two tabs of the same tool would
    // share one KeepAlive'd ToolView.
    const instance = route.query.instance ? `-i${route.query.instance}` : ''
    if (projectId) return `tool-${route.params.fullToolId}-project-${projectId}${instance}`
    return `tool-${route.params.fullToolId}${instance}`
  }
  if (route.name === 'chat') {
    return `chat-${route.params.id}`
  }
  if (route.name === 'collection-detail') {
    return `collection-${route.params.id}`
  }
  if (route.name === 'saved-view') {
    return `saved-view-${route.params.id}`
  }
  // One cached editor instance per Asset (a stack belongs to its
  // asset). Without the asset in the key every asset shares one instance and
  // the second one opened shows the first one's image.
  if (route.name === 'edit-image') {
    return `editor-${route.params.assetId}`
  }
  if (route.name === 'lineage') {
    return `lineage-${route.params.mediaId}`
  }
  if (route.name === 'flow') {
    return `flow-${route.params.id}`
  }
  // Project layout: one cached instance per project, stable across its
  // sub-screens (Assets/Collections/Overview/...). Keying by id (not the bare
  // sub-route name) means leaving to a tool and returning REACTIVATES the same
  // instance instead of remounting — so scroll/state are preserved (like the
  // main browser) and the project isn't reloaded on every sub-screen switch.
  // It also stops different projects from colliding on a shared key
  // (previously both keyed to e.g. "project-assets").
  if (typeof route.name === 'string' && route.name.startsWith('project-')) {
    return `project-${route.params.id}`
  }
  // For other routes, use the route name for consistent caching
  return route.name || route.path
}

// Chrome mode comes from the one viewport source of truth (useViewport):
// wide = sidebar + top bar exactly as before; compact = the sidebar becomes
// an overlay and the compact chrome takes over. On a desktop-sized window
// isCompact is false and nothing here changes.
const { isCompact, isRoomy, width: viewportWidth, fitsRailBesideDetail, keyboardOpen } = useViewport()
// Typing in a tool on a roomy screen (an unfolded foldable): the keyboard takes
// most of the height, so the header steps aside and the prompt gets the rest.
// Tapping away closes the keyboard and brings it (and Run) back.
const typingOnRoomyTool = computed(() => isRoomy.value && keyboardOpen.value && route.name === 'tool')
const isMobile = isCompact

// Roomy compact chrome (unfolded foldable, tablet in the phone shell) can
// keep the drawer docked beside the app. The preference is the user's and
// survives folding; whether it takes effect right now is the window's.
// Without a saved choice the drawer docks only where the content keeps a
// useful width (wide, 840px and up); at medium (a 752px fold) it stays the
// closed drawer, because a 208px rail leaves hub rows, recent cards and the
// tool catalog too narrow. A person who docks it there has chosen, and the
// choice is kept. Hubs may dock at medium by that choice, details (tool,
// chat, editor) only at wide: their columns have no room beside a rail, so
// there the drawer stays a drawer, the way slideshow focus mode hides the
// desktop sidebar. Overlays never dock.
const SIDEBAR_PINNED_KEY = makeProfileKey('sidebar', 'pinned')
// null = never chosen: the window decides (docked at wide, drawer otherwise).
const storedPin = localStorage.getItem(SIDEBAR_PINNED_KEY)
const sidebarPinned = ref(storedPin === '1' ? true : storedPin === '0' ? false : null)
watch(sidebarPinned, (v) => { if (v !== null) localStorage.setItem(SIDEBAR_PINNED_KEY, v ? '1' : '0') })
const sidebarDockable = computed(() => {
  if (!isRoomy.value || slideshowActive.value) return false
  const surface = route.meta?.surface
  if (surface === 'overlay') return false
  // A wide band alone is not enough for a detail: the iPhone Duo's inner
  // screen is 951px wide, and a tool's two columns beside a rail there were
  // cramped. Details dock only where the rail leaves a tablet's worth of room.
  return surface === 'hub' || (viewportWidth.value === 'wide' && fitsRailBesideDetail.value)
})
const sidebarDocked = computed(() => sidebarDockable.value && (sidebarPinned.value ?? viewportWidth.value === 'wide'))
watch(sidebarDocked, (docked) => { if (docked) sidebarOpen.value = false })

// Focus screens (the slideshow, the image editor) hand the docked sidebar's
// space to the picture. It stays mounted, collapsed out of flow, because its
// drop targets and state live in it. Opening it there is the person's choice
// and is kept per profile; the drag peek is only a transient overlay.
const isMacShell = isDesktop() && navigator.platform.toLowerCase().includes('mac')
const focusScreen = computed(() => !isCompact.value && (slideshowActive.value || route.name === 'edit-image'))
const sidebarFocusCollapsed = computed(() => focusScreen.value && !focusSidebarOpen())
const sidebarPeeking = computed(() => sidebarFocusCollapsed.value && dragPeek.value)
function toggleFocusSidebar() { setFocusSidebarOpen(!focusSidebarOpen()) }
let removeDragPeek = null
onMounted(() => { removeDragPeek = installDragPeek() })
onUnmounted(() => { removeDragPeek?.() })

// The header's menu button: on a phone it opens the drawer; where the drawer
// can dock, it pins and unpins instead, so the same button is always "show
// me the sidebar" and never has two meanings on one screen.
function onCompactMenu() {
  if (sidebarDockable.value) {
    sidebarPinned.value = !sidebarDocked.value
    if (!sidebarPinned.value) sidebarOpen.value = false
    return
  }
  openSidebar()
}
// Overlay routes (onboarding, image editor) take the whole screen on compact.
const compactOverlay = computed(() => route.meta?.surface === 'overlay')
// A detail view's title must not outlive its route.
watch(() => route.fullPath, () => clearCompactTitle())
installCompactNav(router)
// Without the sidebar nothing would turn a visited tool/chat/collection into a
// workspace tab (and tool state lives on the tab's instance), so the compact
// chrome runs the same route → tab logic itself.
installWorkspaceTabRoutes(route, () => isCompact.value && !startupPending.value && !isLocked.value && !showConnectionScreen.value)
installRemoteTabClose(router, route)

function openSidebar() {
  sidebarOpen.value = true
}

function closeSidebar() {
  sidebarOpen.value = false
}

// Holding dragged media at the left edge opens the drawer, whose rows take the
// drop. Opened that way, it leaves again when the drag ends.
const DRAG_EDGE_PX = 28
const DRAG_EDGE_DWELL_MS = 250
let dragEdgeTimer = null
let drawerOpenedByDrag = false
function cancelDragEdge() {
  if (dragEdgeTimer) { clearTimeout(dragEdgeTimer); dragEdgeTimer = null }
}
function onCompactMediaDragOver(e) {
  // Finger drags are synthetic (utils/touchDrag); a mouse drag stays as it was.
  if (e.isTrusted) return
  if (!isCompact.value || sidebarDocked.value || sidebarOpen.value || e.clientX > DRAG_EDGE_PX || !carriesMedia(e)) { cancelDragEdge(); return }
  if (dragEdgeTimer) return
  dragEdgeTimer = setTimeout(() => {
    dragEdgeTimer = null
    drawerOpenedByDrag = true
    openSidebar()
  }, DRAG_EDGE_DWELL_MS)
}
function onCompactMediaDragEnd() {
  cancelDragEdge()
  if (drawerOpenedByDrag) closeSidebar()
  drawerOpenedByDrag = false
}
onMounted(() => {
  window.addEventListener('dragover', onCompactMediaDragOver, true)
  window.addEventListener('dragend', onCompactMediaDragEnd, true)
})
onUnmounted(() => {
  cancelDragEdge()
  window.removeEventListener('dragover', onCompactMediaDragOver, true)
  window.removeEventListener('dragend', onCompactMediaDragEnd, true)
})

// The drawer follows the finger: a horizontal drag anywhere on the app
// reveals it (right) or puts it away (left); on release it snaps by distance
// and speed. The left edge belongs to the drawer even over the slideshow;
// elsewhere, vertical intent, horizontal scrollers and the slideshow win.
const DRAWER_W = 276
const drawerDragging = ref(false)
const drawerDragX = ref(0)
const drawerX = computed(() => drawerDragging.value ? drawerDragX.value : (sidebarOpen.value ? 0 : -DRAWER_W))
let dragStartX = 0, dragStartY = 0, dragStartT = 0, dragIntent = null, dragLastX = 0, dragLastT = 0, dragFromEdge = false
function onCompactTouchStart(e) {
  const t = e.touches[0]
  if (!t || e.touches.length > 1 || sidebarDocked.value) { dragIntent = 'no'; return }
  const el = e.target
  dragFromEdge = isDrawerEdgeTouch(e)
  const blocked = !dragFromEdge && el?.closest?.('.bg-slideshow-matt, [data-no-drawer-swipe], input[type="range"], canvas')
  dragIntent = blocked ? 'no' : null
  dragStartX = dragLastX = t.clientX; dragStartY = t.clientY; dragStartT = dragLastT = Date.now()
}
function onCompactTouchMove(e) {
  if (dragIntent === 'no') return
  const t = e.touches[0]
  if (!t) return
  const dx = t.clientX - dragStartX
  const dy = t.clientY - dragStartY
  if (dragIntent === null) {
    if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return
    if (Math.abs(dy) > Math.abs(dx)) { dragIntent = 'no'; return }
    // A right-drag inside something that scrolls sideways is that thing's.
    if (!sidebarOpen.value && !dragFromEdge) {
      let n = e.target
      while (n && n !== e.currentTarget) {
        if (n.scrollWidth > n.clientWidth + 1 && /(auto|scroll)/.test(getComputedStyle(n).overflowX) && n.scrollLeft > 0) { dragIntent = 'no'; return }
        n = n.parentElement
      }
    }
    dragIntent = 'drawer'
    drawerDragging.value = true
  }
  const base = sidebarOpen.value ? 0 : -DRAWER_W
  if (e.cancelable) e.preventDefault()
  drawerDragX.value = Math.max(-DRAWER_W, Math.min(0, base + dx))
  dragLastX = t.clientX; dragLastT = Date.now()
}
function onCompactTouchEnd(e) {
  if (dragIntent !== 'drawer') { dragIntent = null; return }
  const t = e.changedTouches[0]
  const vx = t ? (t.clientX - dragLastX) / Math.max(1, Date.now() - dragLastT) : 0
  const x = drawerDragX.value
  const open = vx > 0.35 ? true : vx < -0.35 ? false : x > -DRAWER_W / 2
  drawerDragging.value = false
  sidebarOpen.value = open
  dragIntent = null
}

// Any navigation closes the drawer (the sidebar's own links already ask for it).
watch(() => route.fullPath, () => { if (isCompact.value) sidebarOpen.value = false })

// Auto-close the overlay sidebar when the viewport grows back to wide.
watch(isCompact, (compact) => {
  if (!compact) sidebarOpen.value = false
})

// Re-sync cloud state whenever the app regains focus. This is the general case
// of returning from an external browser flow — most importantly completing a
// Stripe subscription, after which the set of available cloud models changes
// but nothing else would refetch (the user was already signed in, so no auth
// transition fires). Throttled so rapid focus toggling doesn't spam requests.
let lastFocusSyncAt = 0
const FOCUS_SYNC_THROTTLE_MS = 4000

function handleWindowFocusSync() {
  if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
  void focusLockScreenPinInput()
  const now = Date.now()
  if (now - lastFocusSyncAt < FOCUS_SYNC_THROTTLE_MS) return
  lastFocusSyncAt = now
  // Model availability drives the chat composer's lock, so always resync it.
  refreshAvailableModels()
  // Credits only matter (and 401s only fire) when signed in.
  if (isAuthenticated.value) fetchCloudAccount()
}

function handleVisibilitySync() {
  if (document.visibilityState === 'visible') handleWindowFocusSync()
}

function getActiveTabId() {
  if (route.name === 'tool') {
    return toolRouteTabId(route)
  }
  if (route.name === 'chat') return `chat:${route.params.id}`
  if (route.name === 'collection-detail') return `collection:${route.params.id}`
  if (String(route.name || '').startsWith('project-')) return `project:${route.params.id}`
  if (route.name === 'flow') return `flow:${route.params.id}`
  const editorTabId = editorRouteTabId(route)
  if (editorTabId) return editorTabId
  return null
}

function navigateToTab(tab) {
  if (tab.type === 'tool') {
    router.push(toolTabRoute(tab))
  }
  else if (tab.type === 'chat') router.push({ name: 'chat', params: { id: tab.entityId } })
  else if (tab.type === 'collection') router.push({ name: 'collection-detail', params: { id: tab.entityId } })
  else if (tab.type === 'project') router.push({ name: getLastProjectRoute(tab.entityId), params: { id: tab.entityId } })
  else if (tab.type === 'editor') router.push(editorTabRoute(tab))
  else if (tab.type === 'flow') router.push({ name: 'flow', params: { id: tab.entityId } })
}

async function toggleDeveloperMode() {
  const nextEnabled = !devModeRef.value

  setDevMode(nextEnabled)
  addToast(`Developer mode ${nextEnabled ? 'enabled' : 'disabled'}`, 'info', 2500)

  try {
    await updateDeveloperMode(nextEnabled)
  } catch (error) {
    setDevMode(!nextEnabled)
    addToast('Failed to update developer mode', 'error', 3000)
    console.error('[App] Failed to persist developer mode toggle:', error)
  }
}

function handleKeydown(e) {
  // Cmd/Ctrl+K: focus the global search omnibox
  if ((e.metaKey || e.ctrlKey) && !e.shiftKey && (e.key === 'k' || e.key === 'K')) {
    e.preventDefault()
    requestGlobalSearchFocus()
    return
  }

  // Cmd/Ctrl+, to open Settings
  if ((e.metaKey || e.ctrlKey) && e.key === ',') {
    e.preventDefault()
    settingsOpen.value = true
  }

  // Cmd/Ctrl+Shift+D: toggle developer mode
  if ((e.metaKey || e.ctrlKey) && e.shiftKey && e.code === 'KeyD') {
    e.preventDefault()
    void toggleDeveloperMode()
    return
  }

  // Cmd/Ctrl+Shift+L: lock the current profile now, if it has a PIN set
  if ((e.metaKey || e.ctrlKey) && e.shiftKey && e.code === 'KeyL') {
    e.preventDefault()
    lockCurrentProfileNow()
    return
  }

  // Cmd/Ctrl+R to refresh in Tauri (browser handles this natively)
  if ((e.metaKey || e.ctrlKey) && !e.shiftKey && e.key === 'r' && isDesktop()) {
    e.preventDefault()
    window.location.reload()
  }

  // --- Workspace tab shortcuts ---

  // Cmd/Ctrl+W: Close active workspace tab (blocked for pinned tabs)
  if ((e.metaKey || e.ctrlKey) && !e.shiftKey && e.key === 'w') {
    const activeId = getActiveTabId()
    if (activeId) {
      e.preventDefault()
      const tab = allTabs.value.find(t => t.id === activeId)
      if (tab?.pinned) {
        addToast('Unpin this tab before closing it', 'warning', 3000)
        return
      }
      const next = findNextTab(new Set([activeId]), contextTabIds.value)
      if (next) navigateToTab(next)
      else router.push({ name: 'browse' })
      removeTab(activeId)
    }
  }

  // Cmd/Ctrl+Shift+W: Close the window (same as clicking the red close button).
  // Fires the same CloseRequested event the X does; the Rust handler closes
  // this window if others are open, or hides the last one to keep the
  // backend warm rather than quitting (to the tray on Windows/Linux).
  if ((e.metaKey || e.ctrlKey) && e.shiftKey && (e.key === 'w' || e.key === 'W') && isDesktop()) {
    e.preventDefault()
    void import('./desktop').then(({ desktop }) => {
      void desktop.closeCurrentWindow()
    })
    return
  }

  // Cmd/Ctrl+Shift+T: Reopen last closed tab
  if ((e.metaKey || e.ctrlKey) && e.shiftKey && (e.key === 't' || e.key === 'T')) {
    const reopened = reopenLastClosed()
    if (reopened) {
      e.preventDefault()
      navigateToTab(reopened)
    }
  }

  // Ctrl+Tab: Next tab
  if (e.ctrlKey && !e.shiftKey && e.key === 'Tab') {
    const activeId = getActiveTabId()
    if (activeId) {
      const next = getNextTab(activeId, contextTabIds.value)
      if (next) {
        e.preventDefault()
        navigateToTab(next)
      }
    }
  }

  // Ctrl+Shift+Tab: Previous tab
  if (e.ctrlKey && e.shiftKey && e.key === 'Tab') {
    const activeId = getActiveTabId()
    if (activeId) {
      const prev = getPrevTab(activeId, contextTabIds.value)
      if (prev) {
        e.preventDefault()
        navigateToTab(prev)
      }
    }
  }
}

// Lock screen handlers
async function submitLockScreenPin() {
  if (!lockScreenPin.value || lockScreenSubmitting.value) return

  lockScreenSubmitting.value = true
  lockScreenError.value = ''

  // On a remote server this call crosses the network, and a route that has
  // gone dark answers nothing at all. The spinner must not outlive the
  // person's patience: give up and say so rather than "Verifying..." forever.
  const abort = new AbortController()
  const timer = setTimeout(() => abort.abort(), 20_000)

  try {
    const response = await fetch(`${getApiBase()}/profiles/${currentProfileId.value}/verify-pin`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Profile-ID': currentProfileId.value
      },
      body: JSON.stringify({ pin: lockScreenPin.value }),
      signal: abort.signal
    })

    if (response.ok) {
      // Cache the PIN and reload settings / deferred route before unlocking
      const unlockedProfileId = currentProfileId.value
      cachePin(unlockedProfileId, lockScreenPin.value)
      lockScreenPin.value = ''
      lockScreenError.value = ''
      // The startup settings fetch was rejected while locked, so wildcards,
      // segments, theme, etc. never loaded. Re-run it now that the PIN is cached.
      try {
        await loadAppSettings()
      } catch (e) {
        console.warn('[App] Failed to reload settings after PIN unlock:', e)
      }
      if (!hasCachedPin(unlockedProfileId)) {
        isLocked.value = true
        return
      }
      await resolveDeferredRoute()
      if (!hasCachedPin(unlockedProfileId)) {
        isLocked.value = true
        return
      }
      isLocked.value = false
      scheduleMarketplaceSync()
    } else {
      // The local proxy answers 502/503/504 itself when the active device is
      // gone, unreachable or slow. That is a connection problem, not a PIN
      // problem; the connection screen takes over once the drop is reported.
      const data = connectionFailure(response) ? {} : await response.json().catch(() => ({}))
      lockScreenError.value = pinVerificationError(response, data.detail, activeDeviceName.value)
      lockScreenPin.value = ''
    }
  } catch (error) {
    lockScreenError.value = `Could not reach ${activeDeviceName.value}`
    lockScreenPin.value = ''
    console.error('[App] PIN verification error:', error)
  } finally {
    clearTimeout(timer)
    lockScreenSubmitting.value = false
    // Re-focus input after error
    await nextTick()
    lockScreenPinInput.value?.focus()
  }
}

const { track: trackTelemetry } = useTelemetry()

async function switchToProfileFromLockScreen(profile) {
  // Close dropdown
  lockScreenProfileDropdownOpen.value = false

  // If clicking current profile, do nothing
  if (profile.id === currentProfileId.value) return

  trackTelemetry('profile_switched', {}, 'settings')

  // Desktop app: each profile lives in its own window. This window stays on
  // its (locked) profile; the target profile opens or focuses its own window
  // and shows its own lock screen there if it needs a PIN.
  if (await openProfileWindow(profile.id)) return

  // Always switch and reload onto the target profile's saved route so no
  // prior profile singletons or cached views survive. If the target profile
  // requires a PIN and none is cached, startup lands directly on its lock screen.
  await reloadToProfile(profile.id)
}

// Check if current profile requires PIN on startup
// Load settings and apply all the side effects that depend on them.
// Extracted so it can run both at startup and again after a PIN unlock —
// when booting on a locked profile, the startup fetch is rejected with
// "PIN required", so this must re-run once the PIN is entered or
// settings-derived state (wildcards, segments, theme, etc.) stays empty.
async function loadAppSettings() {
  // The shared snapshot: main.js requested it alongside the roster. Locking
  // discards it, so after an unlock this is a fresh, authorized read.
  const settings = await fetchSettings({ reuse: true })
  // Flows stay hidden until this resolves; feature discovery must not delay startup.
  void loadFlowsPreference().catch(err => console.error('Failed to load Flows preference:', err))
  void loadProductionsPreference().catch(err => console.error('Failed to load video timeline preference:', err))
  setAppModifier(settings.bundle_id, settings.sandbox)
  // App modifier is now set, so localStorage key prefix is stable — purge
  // legacy masks/paint (now in IndexedDB) and the old tool-descriptor cache.
  runStartupCleanup()
  // The shared workspace, before anything below reads it. A failed read leaves
  // the app usable; the next connection tries again.
  await activateWorkspace(settings)
  setCloudBaseUrl(settings.cloud_base_url)
  setDevMode(settings.developer_mode)
  setAppBranch(settings.app_branch)
  setGenerationPreviews({
    images: settings.show_image_generation_previews,
    videos: settings.show_video_generation_previews,
  })
  setTelemetryEnabled(settings.telemetry_enabled)
  const privacyLockdown = settings.privacy_lockdown_active === true
  setPrivacyLockdownActive(privacyLockdown)
  initFeatureFlags(useWebSocket().on)
  // The agent's re-render of an edited print replays its edits in a window.
  initPrintReplay(useWebSocket().on)
  // Account push events (balance/entitlements) -> quiet data refreshes.
  initAccountEvents()
  // Sidebar "finished while away" dots must track even when the sidebar
  // itself is unmounted (mobile, closed), so the singleton starts here.
  useUnseenActivity()
  // Auto update checks start only once Privacy Lockdown state is known, and
  // after the UI is usable: neither is needed to work.
  void scheduleMaintenance('app-updater', () => startUpdaterLoop(privacyLockdown))
  // What's New pill: fetch this version's release notes (same host as the
  // updater), once lockdown state is known.
  void scheduleMaintenance('release-notes', () => initReleaseNotes(privacyLockdown))
  // Cache wildcards and prompt segments for prompt expansion
  if (settings.wildcards) {
    setWildcards(settings.wildcards)
  }
  if (settings.prompt_segments) {
    setSegments(settings.prompt_segments)
  }
  // Notify components that settings (especially bundle_id/sandbox) are now available
  window.dispatchEvent(new CustomEvent('settings-loaded'))
  await syncWorkingContext()
}

/**
 * Whether the window's active device is connected. Outside the desktop shell
 * (or in a shell predating multi-device) there is exactly one backend and no
 * connection state to wait on, so that counts as ready.
 */
async function multiDeviceReady() {
  if (!isDesktop()) return true
  try {
    const { desktop } = await import('./desktop')
    return (await desktop.mdGetState()).connectionState === 'ready'
  } catch {
    return true
  }
}

const FIRST_NAVIGATION_WAIT_MS = 3000

async function retryStartupPinCheck() {
  if (retryingPinCheck.value) return
  retryingPinCheck.value = true
  try {
    await checkStartupPin({ fresh: true })
  } finally {
    retryingPinCheck.value = false
  }
}

async function checkStartupPin({ fresh = false } = {}) {
  let pinVerified = false
  try {
    // In the desktop app each window is pinned to one profile; resolve it
    // before anything profile-scoped runs.
    await initWindowProfile()

    // Fire-and-forget auth init (login is optional, not blocking)
    initAuth()

    // main.js resolved the roster moments ago; validate this window's
    // (possibly pinned) profile against that same snapshot. Fail closed if
    // the roster cannot be read so startup never skips the lock check.
    await loadProfiles({ reuse: !fresh, throwOnError: true })

    // Record where this window landed so the window registry can restore it
    // on relaunch (covers the bootstrap window, which has no pinned profile).
    void reportWindowProfile(currentProfileId.value)

    // The PIN requirement is roster metadata: known without another request.
    // Throws on fetch failure so transient errors fail closed.
    const profileId = currentProfileId.value
    const requiresPin = await profileRequiresPin(profileId)
    pinVerified = true
    pinStatusUnknown.value = false
    const startLocked = requiresPin && !hasCachedPin(profileId)

    // Load settings to get bundle_id/sandbox for localStorage key namespacing.
    // A locked profile's settings are refused ("PIN required"), so they are
    // not requested until submitLockScreenPin() unlocks it. The project list
    // does not depend on settings, so it is requested alongside them.
    if (!startLocked) {
      workingContext.prefetchProjects()
      try {
        await loadAppSettings()
      } catch (e) {
        console.warn('[App] Failed to load app identity from settings:', e)
      }
    }

    // Start persisting route changes
    if (!persistenceSetup) {
      setupPersistence()
      persistenceSetup = true
    }

    // Marketplace maintenance is not required to render the saved workspace;
    // it runs after first paint, and completion announces live changes
    // through the stimpacks-changed event. A locked profile syncs on unlock.
    if (!startLocked) scheduleMarketplaceSync()

    if (startLocked) {
      isLocked.value = true
    } else {
      // Resolve onboarding before exposing the application shell. Otherwise
      // /home gets one paint before this asynchronous startup check redirects.
      //
      // Only when the backend actually answered, though. The onboarding flag
      // is keyed by the bundle id settings supplied; with settings unloaded
      // (backend down, errored, or a remote device still connecting) the key
      // is wrong and the flag reads as absent, which would shove an onboarded
      // user into the wizard. The connection screen owns that case; the
      // window is reloaded from the root once the device comes back.
      //
      // Restoring a saved route reads where navigation started, so the
      // initial navigation should have finished: its guards may still be
      // fetching (an entity deep link checks its owner). Wait for it only
      // briefly; the shell must not hang on a stalled read. If it is still
      // pending, the requested destination is not replaced, and the guard
      // settles it (or falls back with a notice) when its read ends.
      const firstNavigationDone = await Promise.race([
        router.isReady().then(() => true, () => true),
        new Promise(resolve => setTimeout(() => resolve(false), FIRST_NAVIGATION_WAIT_MS)),
      ])
      if (firstNavigationDone) await resolveDeferredRoute()
      const startupReady = isSettingsLoaded() && (await multiDeviceReady())
      // The server's copy lets a new client skip setup of a server that's already
      // set up. A profile added later has none, so this client's own memory of
      // finishing setup still counts.
      const onboarded = syncedStorage.getItem(makeGlobalKey('onboarding_completed')) !== null ||
        localStorage.getItem(makeGlobalKey('onboarding_completed')) !== null
      // The onboarding flag is scoped to the backend this window is driving,
      // so it is per server by design. Acceptance of the terms is not: carry
      // an existing one over to this install before the gate, or the first
      // switch to another server would ask for it a second time.
      if (startupReady) adoptLegacyAcceptance(onboarded)
      // A cached PIN can expire while startup awaits settings or navigation;
      // re-verify synchronously before revealing the shell.
      if (requiresPin && !hasCachedPin(profileId)) {
        isLocked.value = true
        return
      }
      isLocked.value = false
      // The native phone shell has already authenticated and selected a
      // configured server. Fresh web storage does not mean a fresh install.
      if (!['ios', 'android'].includes(desktop.kind) && startupReady && !onboarded) {
        await router.replace({ name: 'onboarding' })
        return
      }
      // Restore saved route if not locked
      if (firstNavigationDone) restoreRoute()
      // Onboarding already finished in some prior launch — check the
      // app-entry readiness gate (ReadinessPanel shows itself when unready).
      void checkStartupReadiness()
    }
  } catch (error) {
    console.error('[App] Failed to resolve startup state:', error)
    // Fail closed: never expose an unlocked workspace when profile PIN
    // status could not be verified. If the device is unreachable,
    // ConnectionScreen takes precedence over the retry gate.
    if (!pinVerified) {
      pinStatusUnknown.value = true
      isLocked.value = true
    }
  } finally {
    // Subscribe before clearing startupPending so the very first paint after
    // startup already reflects a device that turned out to be unreachable.
    await initMultiDevice()
    startupPending.value = false
    await nextTick()
    // The shell (or lock screen) is usable: optional maintenance may begin.
    markStartupUsable()
    void revealMobileInterface()
    if (isLocked.value && !pinStatusUnknown.value) {
      await nextTick()
      lockScreenPinInput.value?.focus()
    }
  }
}

// Focus PIN input when lock screen shows, restore route when unlocking
watch(isLocked, async (locked, wasLocked) => {
  if (locked) {
    if (!pinStatusUnknown.value) await focusLockScreenPinInput()
  } else if (wasLocked) {
    restoreRoute()
    void checkStartupReadiness()
  }
})

watch(flowsEnabled, enabled => {
  if (!enabled && ['flow', 'flows', 'project-flows'].includes(String(route.name))) {
    router.replace(contextRoute('home', workingContext.activeProjectId.value))
  }
})

watch(currentProfileId, (profileId, previousProfileId) => {
  if (profileId && profileId !== previousProfileId) {
    scheduleMarketplaceSync(profileId)
  }
})

// Window title carries the profile name so windows are tellable apart in
// Mission Control / the Window menu / alt-tab.
watch([currentProfileId, profiles], async ([profileId]) => {
  if (!isDesktop()) return
  const name = profiles.value.find(p => p.id === profileId)?.name
  if (!name) return
  try {
    const { desktop } = await import('./desktop')
    await desktop.setWindowTitle(`Stimma — ${name}`)
  } catch {
    // Title is cosmetic; ignore failures.
  }
}, { immediate: true })

// Settings establish the bundle/sandbox storage prefix after the router's
// first navigation. Reconcile explicit destinations against the final key so
// an old project link cannot leave a Library picker above a project browser.
async function syncWorkingContext() {
  // Until settings supply the storage prefix the working-context key is
  // provisional; loadAppSettings() runs this once it is final.
  if (!isSettingsLoaded()) return
  await workingContext.refreshProjects()
  const name = String(route.name || '')
  const explicitId = name.startsWith('project-')
    ? projectIdFrom(route.params.id)
    : name === 'tool' ? projectIdFrom(route.query.project_id) : null
  if (explicitId != null && workingContext.projects.value.some(p => p.id === explicitId)) {
    workingContext.selectProject(explicitId)
  } else if (name === 'tool' && route.query.project_id === '0') {
    workingContext.selectProject(null)
  } else if (['chat', 'collection-detail', 'flow', 'saved-view', 'edit-image', 'lineage'].includes(name) && 'workingProjectId' in route.meta) {
    workingContext.selectProject(route.meta.workingProjectId)
  }
  const section = contextSection(route.name)
  if (section && route.name === section && workingContext.activeProjectId.value != null && route.query.projects !== '1' && route.query.library !== '1') {
    await router.replace({ ...contextRoute(section, workingContext.activeProjectId.value), query: route.query })
  }
}
watch(() => [getCurrentProfileId(), getCurrentDbGuid()], syncWorkingContext, { immediate: true })

// When user signs in via settings, refresh cloud-specific state (credits)
watch(isAuthenticated, async (authenticated) => {
  if (authenticated) {
    // Notify components so cloud account info can refresh
    window.dispatchEvent(new CustomEvent('settings-loaded'))
  }
})

// Cmd/Ctrl+Shift+L: lock the current profile immediately (no-op if it has no PIN)
function lockCurrentProfileNow() {
  const profile = profiles.value.find(p => p.id === currentProfileId.value)
  if (!profile?.has_pin) return

  trackTelemetry('profile_locked', {}, 'settings')
  clearCachedPin(currentProfileId.value)
  lockScreenPin.value = ''
  lockScreenError.value = ''
  isLocked.value = true
}

// Handle auto-lock event from idle timeout
function handleAutoLock(event) {
  const { profileId } = event.detail
  if (profileId === currentProfileId.value) {
    console.log('[App] Auto-lock triggered for profile:', profileId)
    trackTelemetry('profile_locked', {}, 'settings')
    isLocked.value = true
    lockScreenPin.value = ''
    lockScreenError.value = ''
  }
}

let updateIntervalId = null
let updaterLoopStarted = false
const syncedMarketplaceStimpackProfiles = new Set()
const marketplaceStimpackSyncByProfile = new Map()

// Queued behind the usable UI with the rest of optional maintenance. The
// lock and lockdown checks below run when the task does, not when queued.
function scheduleMarketplaceSync(profileId = currentProfileId.value) {
  if (!profileId) return
  void scheduleMaintenance(`marketplace:${profileId}`, () => syncMarketplaceStimpacks(profileId))
}

async function syncMarketplaceStimpacks(profileId = currentProfileId.value) {
  if (isPrivacyLockdownActive()) return
  // A PIN-locked profile rejects these calls, and marking it synced would skip
  // it for the whole session. Unlocking runs the sync instead.
  if (isLocked.value) return
  if (!profileId || syncedMarketplaceStimpackProfiles.has(profileId)) return

  const existingRun = marketplaceStimpackSyncByProfile.get(profileId)
  if (existingRun) {
    await existingRun
    return
  }

  const run = (async () => {
    let stimpacksChanged = false

    // The server runs the same pass on its own schedule; this just asks for
    // it now. Older servers without /sync fall back to the step-by-step path.
    try {
      const result = await syncMarketplace()
      if (result.changed) window.dispatchEvent(new CustomEvent('stimpacks-changed'))
      syncedMarketplaceStimpackProfiles.add(profileId)
      return
    } catch (error) {
      if (error?.response?.status !== 404) {
        console.warn('[App] Failed to sync stimpacks:', error)
        syncedMarketplaceStimpackProfiles.add(profileId)
        return
      }
    }

    try {
      const result = await runAutoInstall()
      if ((result.installed || []).length > 0) {
        stimpacksChanged = true
      }
    } catch (error) {
      console.warn('[App] Failed to auto-install default stimpacks:', error)
    }

    try {
      const updates = await checkStimpackUpdates()
      for (const update of updates) {
        try {
          await updateFromMarketplace(update.name)
          stimpacksChanged = true
        } catch (error) {
          console.warn(`[App] Failed to update stimpack ${update.name}:`, error)
        }
      }
    } catch (error) {
      console.warn('[App] Failed to check for stimpack updates:', error)
    }

    if (stimpacksChanged) {
      window.dispatchEvent(new CustomEvent('stimpacks-changed'))
    }
    syncedMarketplaceStimpackProfiles.add(profileId)
  })()

  marketplaceStimpackSyncByProfile.set(profileId, run)
  try {
    await run
  } finally {
    marketplaceStimpackSyncByProfile.delete(profileId)
  }
}

// Started from loadAppSettings() once Privacy Lockdown state is known.
async function startUpdaterLoop(privacyLockdownActive) {
  if (!updatesEnabled.value) return
  if (privacyLockdownActive) return
  if (updaterLoopStarted) return

  // With several profile windows open, only one may run the update loop —
  // concurrent automatic downloads would collide. The Web Lock is held for
  // as long as the loop runs; if the owning window closes, a waiting window
  // acquires it and takes over. Resolves when this window's first check is
  // done (or at once if another window owns the loop).
  await startExclusiveLoop(typeof navigator === 'undefined' ? undefined : navigator.locks, 'stimma-updater-loop', runUpdaterLoop)
}

// Returns true when the scheduled check loop actually started.
async function runUpdaterLoop() {
  await loadUpdatePreferences()
  // Manual mode: no scheduled checks. Leave the loop unstarted so that
  // switching to automatic/notify later can start it without a restart.
  if (updatePolicy.value === 'manual') return false

  updaterLoopStarted = true
  markUpdaterOwner()
  await checkForUpdates('auto')

  if (updateIntervalId) {
    window.clearInterval(updateIntervalId)
  }
  updateIntervalId = window.setInterval(() => {
    checkForUpdates('auto')
  }, updateCheckIntervalMs(updateChannel.value))
  return true
}

function handleOpenSettings(e) {
  openSettings(e.detail || 'folders')
}

let appMounted = false
onMounted(async () => {
  appMounted = true
  // Idle server update status is optional chrome; keep it off the startup
  // path. An update or restart already underway is tracked immediately.
  // The task completes when the first status read answers.
  if (hasServerOperationInProgress()) void startServerUpdater()
  else void scheduleMaintenance('server-updater', () => (appMounted ? startServerUpdater() : undefined))
  // Guard the root scrolling element the same way as the shell divs.
  const rootGuard = () => {
    const d = document.scrollingElement || document.documentElement
    if (d.scrollTop) d.scrollTop = 0
    if (d.scrollLeft) d.scrollLeft = 0
    const app = document.getElementById('app')
    if (app && app.scrollTop) app.scrollTop = 0
    if (app && app.scrollLeft) app.scrollLeft = 0
  }
  window.addEventListener('scroll', rootGuard, { passive: true })
  document.getElementById('app')?.addEventListener('scroll', rootGuard, { passive: true })

  window.addEventListener('keydown', handleKeydown)
  window.addEventListener('keydown', handleLockScreenKeydown, true)
  window.addEventListener('paste', handleLockScreenPaste, true)
  window.addEventListener('pin-auto-locked', handleAutoLock)
  window.addEventListener('open-settings', handleOpenSettings)
  window.addEventListener('focus', handleWindowFocusSync)
  document.addEventListener('visibilitychange', handleVisibilitySync)

  // Register the WS handler that lets the backend ask us to render
  // .stimmalayout HTML to PNG bytes via the real browser engine.

  // Start idle tracking for PIN timeout
  startIdleTracking()

  // Check if we need PIN entry on startup. This loads settings and starts
  // the updater loop once the settings fetch succeeds.
  checkStartupPin()

})

onUnmounted(() => {
  appMounted = false
  stopIdleTracking()
  stopServerUpdater()
  window.removeEventListener('keydown', handleKeydown)
  window.removeEventListener('keydown', handleLockScreenKeydown, true)
  window.removeEventListener('paste', handleLockScreenPaste, true)
  window.removeEventListener('pin-auto-locked', handleAutoLock)
  window.removeEventListener('open-settings', handleOpenSettings)
  window.removeEventListener('focus', handleWindowFocusSync)
  document.removeEventListener('visibilitychange', handleVisibilitySync)
  if (updateIntervalId) {
    window.clearInterval(updateIntervalId)
    updateIntervalId = null
  }
})
</script>

<style>
/* The docked rail is narrower than the drawer: it shares the screen with the
   content. 232px in the wide band (an iPhone Duo's 951px inner screen keeps
   ~720px), 208px in the medium band (28% of a 752px fold). */
.compact-track.is-docked .compact-drawer {
  width: 232px;
  flex-basis: 232px;
}
.compact-track.is-docked-medium .compact-drawer {
  width: 208px;
  flex-basis: 208px;
}

/* Slide out NavigationSidebar and TopBar in slideshow focus mode */
.navigation-sidebar {
  transition: margin-left 0.3s ease, opacity 0.3s ease, transform 0.15s ease, visibility 0.15s;
}

.top-bar {
  transition: margin-top 0.3s ease, opacity 0.3s ease;
}

body.slideshow-focus-mode .navigation-sidebar:not(.compact-drawer):not(.is-peeking) {
  margin-left: 0 !important;
  width: 0 !important; /* Override inline width style from resizable sidebar */
  flex-basis: 0 !important;
  min-width: 0 !important;
  border-right-width: 0 !important;
  opacity: 0;
  pointer-events: none;
  overflow: hidden;
}

body.slideshow-focus-mode .sidebar-overlay {
  display: none !important;
}

body.slideshow-focus-mode .top-bar {
  margin-top: -56px; /* h-14 = 3.5rem = 56px */
  opacity: 0;
  pointer-events: none;
}

body.slideshow-cursor-hidden,
body.slideshow-cursor-hidden *:not([data-context-menu] *):not([data-context-menu]) {
  cursor: none !important;
}

</style>
