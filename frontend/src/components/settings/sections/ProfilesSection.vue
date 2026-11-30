<template>
  <div>
    <div class="mb-3">
      <h3 class="font-brand text-xl font-semibold leading-tight text-content compact:hidden">Profiles</h3>
      <p class="mt-1 text-xs text-content-tertiary">
        Manage workspace profiles. Each profile has its own media library, markers, and settings.
      </p>
    </div>

    <!-- Profile list -->
    <div class="divide-y divide-edge-subtle">
      <div
        v-for="profile in profiles"
        :key="profile.id"
        class="flex w-full items-center gap-4 px-1 py-3 text-left hover:bg-overlay-subtle"
        :class="{ 'cursor-pointer': profile.id !== currentProfileId }"
        @click="profile.id !== currentProfileId && switchToProfile(profile.id)"
      >
        <div class="flex h-9 w-9 shrink-0 items-center justify-center" :class="profile.id === currentProfileId ? 'text-accent' : 'text-content-secondary'">
          <svg class="h-6 w-6" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.5">
            <path stroke-linecap="round" stroke-linejoin="round" d="M15.75 6a3.75 3.75 0 1 1-7.5 0 3.75 3.75 0 0 1 7.5 0ZM4.501 20.118a7.5 7.5 0 0 1 14.998 0A17.933 17.933 0 0 1 12 21.75c-2.676 0-5.216-.584-7.499-1.632Z" />
          </svg>
        </div>
        <div class="min-w-0 flex-1">
          <div class="truncate text-[13px] text-content">{{ profile.name }}</div>
          <div class="mt-0.5 truncate text-xs text-content-tertiary">
            <span class="font-mono tabular-nums">{{ profile.media_count?.toLocaleString() || 0 }} media file{{ profile.media_count !== 1 ? 's' : '' }}</span><template v-if="profile.has_pin"> · PIN</template>
          </div>
        </div>
        <div v-if="profile.id === currentProfileId" class="shrink-0 inline-flex items-center gap-1.5 text-[11px] text-content-tertiary">
          <span class="w-2 h-2 rounded-full bg-accent-hi"></span>
          Current
        </div>
        <button
          :ref="el => setMenuButtonRef(profile.id, el)"
          @click.stop="toggleProfileMenu(profile.id)"
          class="shrink-0 p-1.5 text-content-tertiary hover:text-content hover:bg-surface-hover rounded transition-colors"
          title="Profile options"
        >
          <svg class="w-4 h-4" fill="currentColor" viewBox="0 0 24 24">
            <path d="M12 8c1.1 0 2-.9 2-2s-.9-2-2-2-2 .9-2 2 .9 2 2 2zm0 2c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2zm0 6c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2z"/>
          </svg>
        </button>
      </div>

      <!-- Empty state -->
      <div v-if="profiles.length === 0" class="text-center py-8 text-content-tertiary">
        No profiles configured
      </div>

      <!-- Create profile row — last child of the divide-y: rule above it
           separates it from the list, nothing trails it. -->
      <button type="button" @click="openCreateModal" class="flex w-full items-center gap-4 px-1 py-3 text-left hover:bg-accent/[0.04]">
        <div class="flex h-9 w-9 shrink-0 items-center justify-center text-accent">
          <svg class="h-icon-nav w-icon-nav" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75"><path stroke-linecap="round" d="M12 5v14M5 12h14" /></svg>
        </div>
        <div class="min-w-0 flex-1">
          <div class="text-[13px] font-medium text-accent-hi">Create profile</div>
          <div class="mt-0.5 truncate text-xs text-content-tertiary">Start a separate library with its own markers and settings.</div>
        </div>
      </button>
    </div>

    <!-- Create profile modal -->
    <Modal :show="showCreateModal" size="sm" @close="closeCreateModal">
      <template #header>
        <h3 class="text-lg font-semibold text-content">Create profile</h3>
      </template>

      <div class="px-6 py-5">
        <label class="block text-xs text-content-tertiary mb-1">Name</label>
        <input
          v-model="newProfileName"
          ref="newProfileInput"
          type="text"
          placeholder="Profile name"
          class="w-full bg-overlay-subtle border border-transparent rounded-md px-3 py-2 text-sm text-content placeholder:text-content-muted focus:outline-none focus:border-accent focus-visible:ring-2 ring-accent/40"
          @keydown.enter="createProfile"
        />
        <p v-if="nameError" class="text-xs text-red-400 mt-1">{{ nameError }}</p>
      </div>

      <template #footer>
        <Button variant="secondary" @click="closeCreateModal">Cancel</Button>
        <Button variant="primary" :disabled="!canCreate || saving" @click="createProfile">
          {{ saving ? 'Creating...' : 'Create' }}
        </Button>
      </template>
    </Modal>

    <!-- Rename profile modal -->
    <Modal :show="!!renameProfile" size="sm" @close="closeRenameModal">
      <template #header>
        <h3 class="text-lg font-semibold text-content">Rename profile</h3>
      </template>

      <div class="px-6 py-5">
        <label class="block text-xs text-content-tertiary mb-1">Name</label>
        <input
          v-model="renameProfileName"
          ref="renameProfileInput"
          type="text"
          placeholder="Profile name"
          class="w-full bg-overlay-subtle border border-transparent rounded-md px-3 py-2 text-sm text-content placeholder:text-content-muted focus:outline-none focus:border-accent focus-visible:ring-2 ring-accent/40"
          @keydown.enter="submitRename"
        />
        <p v-if="renameError" class="text-xs text-red-400 mt-1">{{ renameError }}</p>
        <template v-if="askTargetPin">
          <label class="block text-xs text-content-tertiary mt-3 mb-1">PIN for this profile</label>
          <input
            v-model="targetPin"
            type="password"
            inputmode="numeric"
            maxlength="20"
            placeholder="Enter PIN"
            class="w-full bg-overlay-subtle border border-transparent rounded-md px-3 py-2 text-sm text-content placeholder:text-content-muted focus:outline-none focus:border-accent focus-visible:ring-2 ring-accent/40"
            @keydown.enter="submitRename"
          />
          <p v-if="targetPinError" class="text-xs text-red-400 mt-1">{{ targetPinError }}</p>
        </template>
      </div>

      <template #footer>
        <Button variant="secondary" @click="closeRenameModal">Cancel</Button>
        <Button variant="primary" :disabled="!canRename || saving || (askTargetPin && !targetPin)" @click="submitRename">
          {{ saving ? 'Renaming...' : 'Rename' }}
        </Button>
      </template>
    </Modal>

    <!-- Delete confirmation modal -->
    <Modal :show="!!deleteConfirm" size="md" @close="closeDeleteConfirm">
      <template #header>
        <div class="flex items-center gap-3">
          <div class="w-10 h-10 rounded-full bg-red-500/20 flex items-center justify-center flex-shrink-0">
            <svg class="w-icon-nav h-icon-nav text-red-500" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
              <path stroke-linecap="round" stroke-linejoin="round" d="M12 9v3.75m-9.303 3.376c-.866 1.5.217 3.374 1.948 3.374h14.71c1.73 0 2.813-1.874 1.948-3.374L13.949 3.378c-.866-1.5-3.032-1.5-3.898 0L2.697 16.126ZM12 15.75h.007v.008H12v-.008Z" />
            </svg>
          </div>
          <div>
            <h3 class="text-lg font-semibold text-content">Delete profile</h3>
            <p class="text-xs text-content-tertiary">This action cannot be undone.</p>
          </div>
        </div>
      </template>

      <div v-if="deleteConfirm" class="px-6 py-5">
        <p class="text-sm text-content-secondary mb-2">
          You are about to permanently delete <strong class="text-content">{{ deleteConfirm.name }}</strong>.
        </p>
        <p class="text-sm text-content-tertiary">
          This will destroy:
        </p>
        <ul class="text-sm text-content-tertiary mt-2 ml-4 list-disc space-y-1">
          <li>All asset metadata and thumbnails</li>
          <li>Chat history and conversations</li>
          <li>Markers and collections</li>
          <li>Profile settings and folders</li>
        </ul>
        <template v-if="askTargetPin">
          <label class="block text-xs text-content-tertiary mt-4 mb-1">PIN for this profile</label>
          <input
            v-model="targetPin"
            type="password"
            inputmode="numeric"
            maxlength="20"
            placeholder="Enter PIN"
            class="w-full bg-overlay-subtle border border-transparent rounded-md px-3 py-2 text-sm text-content placeholder:text-content-muted focus:outline-none focus:border-accent focus-visible:ring-2 ring-accent/40"
            @keydown.enter="deleteProfile"
          />
          <p v-if="targetPinError" class="text-xs text-red-400 mt-1">{{ targetPinError }}</p>
        </template>
      </div>

      <template #footer>
        <Button variant="secondary" @click="closeDeleteConfirm">Cancel</Button>
        <Button variant="danger" :disabled="saving || (askTargetPin && !targetPin)" @click="deleteProfile">
          {{ saving ? 'Deleting...' : 'Delete Forever' }}
        </Button>
      </template>
    </Modal>

    <!-- PIN settings modal -->
    <Modal :show="!!pinSettingsProfile" size="sm" @close="closePinSettings">
      <template #header>
        <h3 class="text-lg font-semibold text-content">
          PIN settings — {{ pinSettingsProfile?.name }}
        </h3>
      </template>

      <template v-if="pinSettingsProfile">
        <div class="px-6 py-5">
          <!-- PIN Status -->
          <div class="mb-4 p-3 bg-surface-raised/50 rounded-lg">
            <div class="flex items-center justify-between">
              <div class="flex items-center gap-2">
                <svg
                  class="w-icon-nav h-icon-nav"
                  :class="pinSettingsProfile.has_pin ? 'text-accent' : 'text-content-muted'"
                  fill="none"
                  viewBox="0 0 24 24"
                  stroke="currentColor"
                  stroke-width="2"
                >
                  <path stroke-linecap="round" stroke-linejoin="round" d="M16.5 10.5V6.75a4.5 4.5 0 1 0-9 0v3.75m-.75 11.25h10.5a2.25 2.25 0 0 0 2.25-2.25v-6.75a2.25 2.25 0 0 0-2.25-2.25H6.75a2.25 2.25 0 0 0-2.25 2.25v6.75a2.25 2.25 0 0 0 2.25 2.25Z" />
                </svg>
                <span class="text-sm text-content">
                  {{ pinSettingsProfile.has_pin ? 'PIN enabled' : 'PIN not set' }}
                </span>
              </div>
              <button
                v-if="!pinSettingsProfile.has_pin"
                @click="showSetPinForm = true"
                class="px-3 py-1.5 bg-accent hover:bg-accent/90 text-accent-on text-sm rounded-md font-medium transition-colors"
              >
                Set PIN
              </button>
              <div v-else class="flex gap-2">
                <button
                  @click="showChangePinForm = true"
                  class="px-3 py-1.5 bg-surface-hover hover:bg-surface-active text-content text-sm rounded font-medium transition-colors"
                >
                  Change
                </button>
                <button
                  @click="showRemovePinForm = true"
                  class="px-3 py-1.5 bg-red-600/80 hover:bg-red-600 text-white text-sm rounded font-medium transition-colors"
                >
                  Remove
                </button>
              </div>
            </div>
          </div>

          <!-- Set PIN form (inline) -->
          <div v-if="showSetPinForm" class="mb-4 p-3 bg-surface-raised/50 rounded-lg border border-edge">
            <label class="block text-xs text-content-tertiary mb-1">New PIN (4-20 characters)</label>
            <input
              v-model="newPin"
              type="password"
              inputmode="numeric"
              maxlength="20"
              placeholder="Enter new PIN"
              class="w-full bg-surface-raised border border-edge rounded px-3 py-1.5 text-sm text-content focus:outline-none focus:border-accent mb-2"
              @keydown.enter="submitSetPin"
            />
            <label class="block text-xs text-content-tertiary mb-1">Confirm PIN</label>
            <input
              v-model="confirmPin"
              type="password"
              inputmode="numeric"
              maxlength="20"
              placeholder="Confirm PIN"
              class="w-full bg-surface-raised border border-edge rounded px-3 py-1.5 text-sm text-content focus:outline-none focus:border-accent mb-2"
              @keydown.enter="submitSetPin"
            />
            <p v-if="pinError" class="text-xs text-red-400 mb-2">{{ pinError }}</p>
            <div class="flex gap-2 justify-end">
              <button
                @click="cancelPinForm"
                class="px-3 py-1.5 bg-surface-hover hover:bg-surface-active text-content text-sm rounded font-medium transition-colors"
              >
                Cancel
              </button>
              <button
                @click="submitSetPin"
                :disabled="!canSetPin || savingPin"
                class="px-3 py-1.5 bg-accent hover:bg-accent/90 disabled:opacity-50 disabled:cursor-not-allowed text-accent-on text-sm rounded-md font-medium transition-colors"
              >
                {{ savingPin ? 'Setting...' : 'Set PIN' }}
              </button>
            </div>
          </div>

          <!-- Change PIN form (inline) -->
          <div v-if="showChangePinForm" class="mb-4 p-3 bg-surface-raised/50 rounded-lg border border-edge">
            <label class="block text-xs text-content-tertiary mb-1">Current PIN</label>
            <input
              v-model="currentPin"
              type="password"
              inputmode="numeric"
              maxlength="20"
              placeholder="Enter current PIN"
              class="w-full bg-surface-raised border border-edge rounded px-3 py-1.5 text-sm text-content focus:outline-none focus:border-accent mb-2"
            />
            <label class="block text-xs text-content-tertiary mb-1">New PIN (4-20 characters)</label>
            <input
              v-model="newPin"
              type="password"
              inputmode="numeric"
              maxlength="20"
              placeholder="Enter new PIN"
              class="w-full bg-surface-raised border border-edge rounded px-3 py-1.5 text-sm text-content focus:outline-none focus:border-accent mb-2"
            />
            <label class="block text-xs text-content-tertiary mb-1">Confirm new PIN</label>
            <input
              v-model="confirmPin"
              type="password"
              inputmode="numeric"
              maxlength="20"
              placeholder="Confirm new PIN"
              class="w-full bg-surface-raised border border-edge rounded px-3 py-1.5 text-sm text-content focus:outline-none focus:border-accent mb-2"
              @keydown.enter="submitChangePin"
            />
            <p v-if="pinError" class="text-xs text-red-400 mb-2">{{ pinError }}</p>
            <div class="flex gap-2 justify-end">
              <button
                @click="cancelPinForm"
                class="px-3 py-1.5 bg-surface-hover hover:bg-surface-active text-content text-sm rounded font-medium transition-colors"
              >
                Cancel
              </button>
              <button
                @click="submitChangePin"
                :disabled="!canChangePin || savingPin"
                class="px-3 py-1.5 bg-accent hover:bg-accent/90 disabled:opacity-50 disabled:cursor-not-allowed text-accent-on text-sm rounded-md font-medium transition-colors"
              >
                {{ savingPin ? 'Changing...' : 'Change PIN' }}
              </button>
            </div>
          </div>

          <!-- Remove PIN form (inline) -->
          <div v-if="showRemovePinForm" class="mb-4 p-3 bg-red-500/10 rounded-lg">
            <p class="text-sm text-content-secondary mb-3">Enter your current PIN to remove protection.</p>
            <label class="block text-xs text-content-tertiary mb-1">Current PIN</label>
            <input
              v-model="currentPin"
              type="password"
              inputmode="numeric"
              maxlength="20"
              placeholder="Enter current PIN"
              class="w-full bg-surface-raised border border-edge rounded px-3 py-1.5 text-sm text-content focus:outline-none focus:border-accent mb-2"
              @keydown.enter="submitRemovePin"
            />
            <p v-if="pinError" class="text-xs text-red-400 mb-2">{{ pinError }}</p>
            <div class="flex gap-2 justify-end">
              <button
                @click="cancelPinForm"
                class="px-3 py-1.5 bg-surface-hover hover:bg-surface-active text-content text-sm rounded font-medium transition-colors"
              >
                Cancel
              </button>
              <button
                @click="submitRemovePin"
                :disabled="!currentPin || savingPin"
                class="px-3 py-1.5 bg-red-600 hover:bg-red-700 disabled:opacity-50 text-white text-sm rounded font-medium transition-colors"
              >
                {{ savingPin ? 'Removing...' : 'Remove PIN' }}
              </button>
            </div>
          </div>

          <!-- Idle timeout setting (only when PIN is set) -->
          <div v-if="pinSettingsProfile.has_pin && !showSetPinForm && !showChangePinForm && !showRemovePinForm" class="mb-4">
            <label class="block text-xs text-content-tertiary mb-2">Auto-lock after inactivity</label>
            <div class="flex items-center gap-3">
              <input
                type="range"
                :value="pinIdleTimeout"
                @input="pinIdleTimeout = parseInt($event.target.value)"
                @change="updateIdleTimeout"
                min="1"
                max="60"
                step="1"
                class="flex-1 h-2 bg-surface-raised rounded-lg appearance-none cursor-pointer accent-accent"
              />
              <span class="text-sm text-content w-20 text-right">{{ pinIdleTimeout }} min</span>
            </div>
          </div>

        </div>
      </template>

      <template #footer>
        <Button variant="secondary" @click="closePinSettings">Close</Button>
      </template>
    </Modal>

    <!-- Profile menu dropdown (teleported to avoid overflow clipping) -->
    <Teleport to="body">
      <div
        v-if="openMenuId && menuPosition"
        data-profile-menu
        class="fixed bg-surface border border-edge rounded-lg shadow-lg py-1 w-40 z-menu"
        :style="{ top: menuPosition.top + 'px', left: menuPosition.left + 'px' }"
      >
        <!-- Move Up -->
        <button
          @click.stop="moveProfile(openMenuId, -1)"
          :disabled="getProfileIndex(openMenuId) === 0"
          class="w-full px-3 py-1.5 text-left text-sm flex items-center gap-2 transition-colors"
          :class="getProfileIndex(openMenuId) === 0 ? 'text-content-muted cursor-not-allowed' : 'text-content hover:bg-surface-hover'"
        >
          <svg class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M4.5 15.75l7.5-7.5 7.5 7.5" />
          </svg>
          Move Up
        </button>
        <!-- Move Down -->
        <button
          @click.stop="moveProfile(openMenuId, 1)"
          :disabled="getProfileIndex(openMenuId) === profiles.length - 1"
          class="w-full px-3 py-1.5 text-left text-sm flex items-center gap-2 transition-colors"
          :class="getProfileIndex(openMenuId) === profiles.length - 1 ? 'text-content-muted cursor-not-allowed' : 'text-content hover:bg-surface-hover'"
        >
          <svg class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M19.5 8.25l-7.5 7.5-7.5-7.5" />
          </svg>
          Move Down
        </button>
        <div class="border-t border-edge my-1"></div>
        <!-- Set/Change PIN -->
        <button
          @click.stop="openPinSettingsFromMenu()"
          class="w-full px-3 py-1.5 text-left text-sm text-content hover:bg-surface-hover flex items-center gap-2"
        >
          <svg class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M16.5 10.5V6.75a4.5 4.5 0 1 0-9 0v3.75m-.75 11.25h10.5a2.25 2.25 0 0 0 2.25-2.25v-6.75a2.25 2.25 0 0 0-2.25-2.25H6.75a2.25 2.25 0 0 0-2.25 2.25v6.75a2.25 2.25 0 0 0 2.25 2.25Z" />
          </svg>
          {{ getProfileById(openMenuId)?.has_pin ? 'Change PIN' : 'Set PIN' }}
        </button>
        <!-- Rename -->
        <button
          @click.stop="openRenameModalFromMenu()"
          class="w-full px-3 py-1.5 text-left text-sm text-content hover:bg-surface-hover flex items-center gap-2"
        >
          <svg class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
            <path stroke-linecap="round" stroke-linejoin="round" d="M16.862 4.487l1.687-1.688a1.875 1.875 0 112.652 2.652L10.582 16.07a4.5 4.5 0 01-1.897 1.13L6 18l.8-2.685a4.5 4.5 0 011.13-1.897l8.932-8.931zm0 0L19.5 7.125M18 14v4.75A2.25 2.25 0 0115.75 21H5.25A2.25 2.25 0 013 18.75V8.25A2.25 2.25 0 015.25 6H10" />
          </svg>
          Rename
        </button>
        <template v-if="openMenuId !== currentProfileId">
          <div class="border-t border-edge my-1"></div>
          <!-- Delete -->
          <button
            @click.stop="confirmDeleteFromMenu()"
            class="w-full px-3 py-1.5 text-left text-sm text-red-400 hover:bg-surface-hover flex items-center gap-2"
          >
            <svg class="w-4 h-4" viewBox="0 0 24 24" fill="currentColor">
              <path fill-rule="evenodd" d="M16.5 4.478v.227a48.816 48.816 0 0 1 3.878.512.75.75 0 1 1-.256 1.478l-.209-.035-1.005 13.07a3 3 0 0 1-2.991 2.77H8.084a3 3 0 0 1-2.991-2.77L4.087 6.66l-.209.035a.75.75 0 0 1-.256-1.478A48.567 48.567 0 0 1 7.5 4.705v-.227c0-1.564 1.213-2.9 2.816-2.951a52.662 52.662 0 0 1 3.369 0c1.603.051 2.815 1.387 2.815 2.951Zm-6.136-1.452a51.196 51.196 0 0 1 3.273 0C14.39 3.05 15 3.684 15 4.478v.113a49.488 49.488 0 0 0-6 0v-.113c0-.794.609-1.428 1.364-1.452Zm-.355 5.945a.75.75 0 1 0-1.5.058l.347 9a.75.75 0 1 0 1.499-.058l-.346-9Zm5.48.058a.75.75 0 1 0-1.498-.058l-.347 9a.75.75 0 0 0 1.5.058l.345-9Z" clip-rule="evenodd" />
            </svg>
            Delete
          </button>
        </template>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
import { ref, computed, watch, nextTick, onMounted, onUnmounted } from 'vue'
import { getApiBase } from '../../../apiConfig'
import { cachePin, getCachedPin, rejectCachedPin, syncPinTimeouts } from '../../../composables/usePinLock'
import { mediaCacheCoordinator } from '../../../composables/useMediaCacheSync'
import Modal from '../../ui/Modal.vue'
import Button from '../../ui/Button.vue'

const props = defineProps({
  profiles: {
    type: Array,
    default: () => []
  },
  currentProfileId: {
    type: String,
    required: true
  }
})

const emit = defineEmits(['update', 'create', 'delete', 'switch', 'reorder'])

const saving = ref(false)

// 3-dot menu state
const openMenuId = ref(null)
const menuPosition = ref(null)
const menuButtonRefs = ref({})

function setMenuButtonRef(profileId, el) {
  if (el) {
    menuButtonRefs.value[profileId] = el
  } else {
    delete menuButtonRefs.value[profileId]
  }
}

function toggleProfileMenu(profileId) {
  if (openMenuId.value === profileId) {
    openMenuId.value = null
    menuPosition.value = null
  } else {
    const button = menuButtonRefs.value[profileId]
    if (button) {
      const rect = button.getBoundingClientRect()
      menuPosition.value = {
        top: rect.bottom + 4,
        left: rect.right - 160 // Align right edge of menu (w-40 = 160px) with button
      }
    }
    openMenuId.value = profileId
  }
}

function closeMenu() {
  openMenuId.value = null
  menuPosition.value = null
}

function getProfileIndex(profileId) {
  return props.profiles.findIndex(p => p.id === profileId)
}

function getProfileById(profileId) {
  return props.profiles.find(p => p.id === profileId)
}

// Menu action helpers (get profile from openMenuId and close menu)
function openPinSettingsFromMenu() {
  const profile = getProfileById(openMenuId.value)
  closeMenu()
  if (profile) openPinSettings(profile)
}

function openRenameModalFromMenu() {
  const profile = getProfileById(openMenuId.value)
  closeMenu()
  if (profile) openRenameModal(profile)
}

function confirmDeleteFromMenu() {
  const profile = getProfileById(openMenuId.value)
  closeMenu()
  if (profile) confirmDelete(profile)
}

async function moveProfile(profileId, direction) {
  const currentIndex = getProfileIndex(profileId)
  const newIndex = currentIndex + direction

  if (newIndex < 0 || newIndex >= props.profiles.length) return

  // Create new order by swapping
  const newOrder = props.profiles.map(p => p.id)
  ;[newOrder[currentIndex], newOrder[newIndex]] = [newOrder[newIndex], newOrder[currentIndex]]

  closeMenu()

  // Call the reorder API
  try {
    const response = await fetch(`${getApiBase()}/profiles/reorder`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Profile-ID': props.currentProfileId
      },
      body: JSON.stringify({ profile_ids: newOrder })
    })

    if (response.ok) {
      emit('reorder', newOrder)
    } else {
      console.error('[ProfilesSection] Failed to reorder profiles')
    }
  } catch (error) {
    console.error('[ProfilesSection] Reorder error:', error)
  }
}

// Close menu when clicking outside
function handleClickOutside(event) {
  if (openMenuId.value && !event.target.closest('[data-profile-menu]')) {
    closeMenu()
  }
}

onMounted(() => {
  document.addEventListener('click', handleClickOutside)
})

onUnmounted(() => {
  document.removeEventListener('click', handleClickOutside)
})
const showCreateModal = ref(false)
const newProfileName = ref('')
const deleteConfirm = ref(null)
const newProfileInput = ref(null)

// Rename modal state
const renameProfile = ref(null)
const renameProfileName = ref('')
const renameProfileInput = ref(null)

// PIN settings modal state
const pinSettingsProfile = ref(null)
const showSetPinForm = ref(false)
const showChangePinForm = ref(false)
const showRemovePinForm = ref(false)
const currentPin = ref('')
const newPin = ref('')
const confirmPin = ref('')
const pinError = ref('')
const savingPin = ref(false)
const pinIdleTimeout = ref(30)

// Focus modal inputs when opened (Modal focuses its card first)
watch(showCreateModal, async (isOpen) => {
  if (isOpen) {
    await nextTick()
    newProfileInput.value?.focus()
  }
})

watch(renameProfile, async (profile) => {
  if (profile) {
    await nextTick()
    renameProfileInput.value?.focus()
    renameProfileInput.value?.select()
  }
})

// Validation
function isNameUnique(name, excludeId = null) {
  const normalizedName = name.trim().toLowerCase()
  return !props.profiles.some(p => p.name.toLowerCase() === normalizedName && p.id !== excludeId)
}

const nameError = computed(() => {
  if (!newProfileName.value.trim()) return null
  if (!isNameUnique(newProfileName.value)) return 'A profile with this name already exists'
  return null
})

const canCreate = computed(() => {
  if (!newProfileName.value.trim()) return false
  if (nameError.value) return false
  return true
})

const renameError = computed(() => {
  if (!renameProfileName.value.trim()) return null
  if (!isNameUnique(renameProfileName.value, renameProfile.value?.id)) return 'A profile with this name already exists'
  return null
})

const canRename = computed(() => {
  if (!renameProfileName.value.trim()) return false
  if (renameError.value) return false
  if (renameProfileName.value.trim() === renameProfile.value?.name) return false
  return true
})

// Renaming or deleting a PIN-protected profile takes its PIN, which this
// window may not hold (it's on another profile, or the PIN expired).
const targetPin = ref('')
const targetPinError = ref('')
const askTargetPin = ref(false)
// Bumped whenever a dialog opens or closes: a PIN check that finishes after
// that belongs to a dialog that is gone, and must not act.
let dialogOpening = 0

function resetTargetPin(profile = null) {
  dialogOpening++
  targetPin.value = ''
  targetPinError.value = ''
  askTargetPin.value = !!profile?.has_pin && !getCachedPin(profile.id)
}

/**
 * The PIN to send for `profile` (null when it has none), or undefined when
 * it isn't accepted. A cached PIN is checked too: it may have changed
 * elsewhere, and then it's forgotten and the dialog asks for the PIN.
 */
async function targetPinFor(profile, opening) {
  if (!profile.has_pin) return null
  const pin = askTargetPin.value ? targetPin.value : getCachedPin(profile.id)
  targetPinError.value = ''
  if (!pin) {
    // The cached PIN expired while the dialog was open.
    askTargetPin.value = true
    return undefined
  }
  const response = await fetch(`${getApiBase()}/profiles/${profile.id}/verify-pin`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ pin }),
  })
  if (opening !== dialogOpening) return undefined
  if (response.ok) return pin
  if (response.status !== 401) {
    targetPinError.value = 'Could not check the PIN'
  } else if (askTargetPin.value) {
    targetPinError.value = 'Incorrect PIN'
  } else {
    rejectCachedPin(profile.id, pin)
    askTargetPin.value = true
  }
  return undefined
}

// Rename modal functions
function openRenameModal(profile) {
  resetTargetPin(profile)
  renameProfile.value = profile
  renameProfileName.value = profile.name
}

function closeRenameModal() {
  renameProfile.value = null
  renameProfileName.value = ''
  resetTargetPin()
}

async function submitRename() {
  if (!canRename.value || saving.value || !renameProfile.value) return

  const profile = renameProfile.value
  const name = renameProfileName.value.trim()
  const opening = dialogOpening
  saving.value = true
  try {
    const pin = await targetPinFor(profile, opening)
    // The dialog may have closed or reopened meanwhile.
    if (pin === undefined || opening !== dialogOpening) return
    emit('update', { profileId: profile.id, data: { name }, pin })
    closeRenameModal()
  } catch (error) {
    if (opening === dialogOpening) targetPinError.value = 'Could not check the PIN'
  } finally {
    saving.value = false
  }
}

// Create modal functions
function openCreateModal() {
  newProfileName.value = ''
  showCreateModal.value = true
}

function closeCreateModal() {
  showCreateModal.value = false
  newProfileName.value = ''
}

async function createProfile() {
  if (!canCreate.value || saving.value) return

  saving.value = true
  try {
    emit('create', newProfileName.value.trim())
    closeCreateModal()
  } finally {
    saving.value = false
  }
}

// Switch profile
function switchToProfile(profileId) {
  emit('switch', profileId)
}

// Delete functions
function confirmDelete(profile) {
  resetTargetPin(profile)
  deleteConfirm.value = profile
}

function closeDeleteConfirm() {
  deleteConfirm.value = null
  resetTargetPin()
}

async function deleteProfile() {
  if (!deleteConfirm.value || saving.value) return

  const profile = deleteConfirm.value
  const opening = dialogOpening
  saving.value = true
  try {
    const pin = await targetPinFor(profile, opening)
    // The dialog may have closed or reopened meanwhile.
    if (pin === undefined || opening !== dialogOpening) return
    emit('delete', profile.id, pin)
    closeDeleteConfirm()
  } catch (error) {
    if (opening === dialogOpening) targetPinError.value = 'Could not check the PIN'
  } finally {
    saving.value = false
  }
}

// PIN settings functions
const canSetPin = computed(() => {
  if (!newPin.value || newPin.value.length < 4) return false
  if (newPin.value !== confirmPin.value) return false
  return true
})

const canChangePin = computed(() => {
  if (!currentPin.value) return false
  if (!newPin.value || newPin.value.length < 4) return false
  if (newPin.value !== confirmPin.value) return false
  return true
})

function openPinSettings(profile) {
  pinSettingsProfile.value = profile
  pinIdleTimeout.value = profile.pin_idle_timeout_minutes || 30
  resetPinForms()
}

function closePinSettings() {
  pinSettingsProfile.value = null
  resetPinForms()
}

function resetPinForms() {
  showSetPinForm.value = false
  showChangePinForm.value = false
  showRemovePinForm.value = false
  currentPin.value = ''
  newPin.value = ''
  confirmPin.value = ''
  pinError.value = ''
}

function cancelPinForm() {
  resetPinForms()
}

async function submitSetPin() {
  if (!canSetPin.value || savingPin.value || !pinSettingsProfile.value) return

  if (newPin.value !== confirmPin.value) {
    pinError.value = 'PINs do not match'
    return
  }

  savingPin.value = true
  pinError.value = ''

  try {
    const response = await fetch(`${getApiBase()}/profiles/${pinSettingsProfile.value.id}/pin`, {
      method: 'PATCH',
      headers: {
        'Content-Type': 'application/json',
        'X-Profile-ID': pinSettingsProfile.value.id
      },
      body: JSON.stringify({ new_pin: newPin.value })
    })

    if (response.ok) {
      const data = await response.json().catch(() => ({}))
      const dbGuid = data?.db_guid || pinSettingsProfile.value.db_guid
      if (dbGuid) {
        void mediaCacheCoordinator.handleProfileUpdatedEvent({ db_guid: dbGuid, has_pin: true })
      }
      // Cache the PIN immediately so user doesn't get locked out
      cachePin(pinSettingsProfile.value.id, newPin.value, { reauthorize: true })
      // Update local profile state
      pinSettingsProfile.value = { ...pinSettingsProfile.value, has_pin: true }
      // Emit update to refresh profiles list
      emit('update', { profileId: pinSettingsProfile.value.id, data: { has_pin: true } })
      resetPinForms()
    } else {
      const data = await response.json().catch(() => ({}))
      pinError.value = data.detail || 'Failed to set PIN'
    }
  } catch (error) {
    pinError.value = 'Failed to set PIN'
    console.error('[ProfilesSection] Set PIN error:', error)
  } finally {
    savingPin.value = false
  }
}

async function submitChangePin() {
  if (!canChangePin.value || savingPin.value || !pinSettingsProfile.value) return

  if (newPin.value !== confirmPin.value) {
    pinError.value = 'PINs do not match'
    return
  }

  savingPin.value = true
  pinError.value = ''

  try {
    const response = await fetch(`${getApiBase()}/profiles/${pinSettingsProfile.value.id}/pin`, {
      method: 'PATCH',
      headers: {
        'Content-Type': 'application/json',
        'X-Profile-ID': pinSettingsProfile.value.id
      },
      body: JSON.stringify({ current_pin: currentPin.value, new_pin: newPin.value })
    })

    if (response.ok) {
      // Cache the new PIN so user doesn't get locked out
      cachePin(pinSettingsProfile.value.id, newPin.value, { reauthorize: true })
      resetPinForms()
    } else {
      const data = await response.json().catch(() => ({}))
      pinError.value = data.detail || 'Failed to change PIN'
    }
  } catch (error) {
    pinError.value = 'Failed to change PIN'
    console.error('[ProfilesSection] Change PIN error:', error)
  } finally {
    savingPin.value = false
  }
}

async function submitRemovePin() {
  if (!currentPin.value || savingPin.value || !pinSettingsProfile.value) return

  savingPin.value = true
  pinError.value = ''

  try {
    const response = await fetch(`${getApiBase()}/profiles/${pinSettingsProfile.value.id}/pin`, {
      method: 'PATCH',
      headers: {
        'Content-Type': 'application/json',
        'X-Profile-ID': pinSettingsProfile.value.id
      },
      body: JSON.stringify({ current_pin: currentPin.value, new_pin: null })
    })

    if (response.ok) {
      const data = await response.json().catch(() => ({}))
      const dbGuid = data?.db_guid || pinSettingsProfile.value.db_guid
      if (dbGuid) {
        void mediaCacheCoordinator.handleProfileUpdatedEvent({ db_guid: dbGuid, has_pin: false })
      }
      // Update local profile state
      pinSettingsProfile.value = { ...pinSettingsProfile.value, has_pin: false }
      // Emit update to refresh profiles list
      emit('update', { profileId: pinSettingsProfile.value.id, data: { has_pin: false } })
      resetPinForms()
    } else {
      const data = await response.json().catch(() => ({}))
      pinError.value = data.detail || 'Failed to remove PIN'
    }
  } catch (error) {
    pinError.value = 'Failed to remove PIN'
    console.error('[ProfilesSection] Remove PIN error:', error)
  } finally {
    savingPin.value = false
  }
}

async function updateIdleTimeout() {
  if (!pinSettingsProfile.value) return

  try {
    const response = await fetch(`${getApiBase()}/profiles/${pinSettingsProfile.value.id}/pin-settings`, {
      method: 'PATCH',
      headers: {
        'Content-Type': 'application/json',
        'X-Profile-ID': pinSettingsProfile.value.id
      },
      body: JSON.stringify({ pin_idle_timeout_minutes: pinIdleTimeout.value })
    })

    if (response.ok) {
      // Update local profile state
      pinSettingsProfile.value = { ...pinSettingsProfile.value, pin_idle_timeout_minutes: pinIdleTimeout.value }
      syncPinTimeouts([pinSettingsProfile.value])
    } else {
      console.error('[ProfilesSection] Failed to update idle timeout')
    }
  } catch (error) {
    console.error('[ProfilesSection] Update idle timeout error:', error)
  }
}

// Focus PIN settings modal when opened
watch(pinSettingsProfile, async (profile) => {
  if (profile) {
    await nextTick()
    pinSettingsModalRef.value?.focus()
  }
})
</script>
