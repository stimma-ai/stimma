<template>
  <div
    @dragover.prevent="isDragging = true"
    @dragleave.prevent="isDragging = false"
    @drop.prevent="handleDrop"
  >
    <div class="mb-3 flex items-start justify-between gap-4">
      <div class="min-w-0">
        <h3 class="font-brand text-xl font-semibold leading-tight text-content compact:hidden">Stimpacks</h3>
        <p class="mt-1 max-w-xl text-xs text-content-tertiary">
          Stimpacks extend Stimma with new skills and capabilities. Drop a .md or .zip file here to install one.
        </p>
      </div>
      <div class="flex shrink-0 items-center gap-1">
        <button
          v-if="canOpenFolder"
          @click="openStimpacksFolder"
          class="flex items-center gap-1.5 whitespace-nowrap rounded-md px-2 py-1 text-xs text-content-tertiary transition-colors hover:bg-overlay-subtle hover:text-content-secondary"
          title="Open the profile's stimpacks folder — packs dropped or edited here load live"
        >
          <svg class="h-3.5 w-3.5" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
            <path stroke-linecap="round" stroke-linejoin="round" d="M2.25 12.75V12A2.25 2.25 0 0 1 4.5 9.75h15A2.25 2.25 0 0 1 21.75 12v.75m-8.69-6.44-2.12-2.12a1.5 1.5 0 0 0-1.061-.44H4.5A2.25 2.25 0 0 0 2.25 6v12a2.25 2.25 0 0 0 2.25 2.25h15A2.25 2.25 0 0 0 21.75 18V9a2.25 2.25 0 0 0-2.25-2.25h-5.379a1.5 1.5 0 0 1-1.06-.44Z" />
          </svg>
          <span>Open folder</span>
        </button>
        <button
          @click="showCatalog = true"
          class="flex items-center gap-1.5 whitespace-nowrap rounded-md px-2 py-1 text-xs text-accent transition-colors hover:bg-accent/10"
        >
          <svg class="h-3.5 w-3.5" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
            <path stroke-linecap="round" stroke-linejoin="round" d="M12 4v16m8-8H4" />
          </svg>
          <span>Add stimpack</span>
        </button>
      </div>
    </div>

    <!-- Loading state -->
    <div v-if="loading" class="flex justify-center py-12">
      <div class="h-6 w-6 animate-spin rounded-full border-2 border-edge border-t-content-secondary"></div>
    </div>

    <!-- Drag-drop zone + stimpack list -->
    <div v-else>
      <!-- Drag overlay -->
      <div
        v-if="isDragging"
        class="flex items-center justify-center rounded-lg border-2 border-dashed border-accent/50 bg-accent/5 py-12"
      >
        <p class="text-sm text-accent">Drop .md or .zip file to install stimpack</p>
      </div>

      <!-- Installed stimpacks grid -->
      <template v-else>
        <!-- The user's own versions of built-in skills -->
        <div v-if="overrides.length > 0" class="mb-4 rounded-lg bg-overlay-faint px-4 py-3">
          <h4 class="text-[13px] font-semibold text-content">Your versions of built-in skills</h4>
          <p class="mt-0.5 text-xs text-content-tertiary">These are used instead of the built-in skill and don't get its updates.</p>
          <div class="mt-2 divide-y divide-edge-subtle">
            <div
              v-for="override in overrides"
              :key="override.name"
              class="flex items-center justify-between gap-4 py-2"
            >
              <div class="min-w-0">
                <p class="truncate text-[13px] text-content">{{ override.display_name }}</p>
                <p class="truncate text-xs text-content-tertiary">Replaces {{ override.original_display_name }} from {{ override.original_pack_display_name }}</p>
              </div>
              <button
                @click="handleResetOverride(override)"
                class="shrink-0 rounded-md px-2 py-1 text-xs text-accent transition-colors hover:bg-accent/10"
              >
                Reset
              </button>
            </div>
          </div>
        </div>

        <div v-if="stimpacks.length > 0" class="grid grid-cols-[repeat(auto-fill,minmax(300px,1fr))] gap-2.5">
          <div
            v-for="stimpack in stimpacks"
            :key="stimpack.name"
            class="relative group rounded-lg p-4 h-[140px] flex flex-col gap-2 transition-colors bg-overlay-faint hover:bg-overlay-subtle"
          >
            <!-- 3-dots menu (hover-revealed; dropdown is teleported below) -->
            <div class="absolute top-2 right-2">
              <button
                :ref="el => setMenuButtonRef(stimpack.name, el)"
                @click.stop="toggleContextMenu(stimpack.name)"
                class="w-7 h-7 flex items-center justify-center rounded-md text-content-muted hover:text-content hover:bg-overlay-light opacity-0 group-hover:opacity-100 transition-opacity"
                :class="openContextMenu === stimpack.name ? 'opacity-100' : ''"
              >
                <svg class="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke-width="1.5" stroke="currentColor">
                  <path stroke-linecap="round" stroke-linejoin="round" d="M6.75 12a.75.75 0 1 1-1.5 0 .75.75 0 0 1 1.5 0ZM12.75 12a.75.75 0 1 1-1.5 0 .75.75 0 0 1 1.5 0ZM18.75 12a.75.75 0 1 1-1.5 0 .75.75 0 0 1 1.5 0Z" />
                </svg>
              </button>
            </div>

            <!-- Title + source -->
            <div class="min-w-0 pr-8">
              <h4 class="text-content text-[14px] leading-tight font-brand font-semibold truncate">{{ stimpack.display_name || stimpack.name }}</h4>
              <div class="mt-1.5 flex items-center gap-1.5 text-[11px] text-content-tertiary">
                <span
                  class="w-[5px] h-[5px] rounded-full flex-shrink-0"
                  :class="stimpack.is_dev || stimpack.tier === 'marketplace' ? 'bg-accent' : 'bg-content-muted/70'"
                ></span>
                <template v-if="stimpack.tier === 'marketplace' && marketplaceAuthor(stimpack)">
                  <img
                    v-if="marketplaceAvatarKey(stimpack) && !failedAvatars.has(marketplaceAvatarKey(stimpack))"
                    :src="avatarUrl(marketplaceAvatarKey(stimpack))"
                    alt=""
                    class="w-3.5 h-3.5 rounded-full object-cover"
                    @error="handleAvatarError(marketplaceAvatarKey(stimpack))"
                  />
                  <span class="truncate">{{ marketplaceAuthor(stimpack) }}</span>
                </template>
                <span v-else class="truncate">
                  {{ stimpack.is_dev ? 'Dev repo' : (stimpack.author === 'user' ? 'Custom' : stimpack.author === 'agent' ? 'Made by agent' : stimpack.author) }}
                </span>
              </div>
            </div>

            <!-- Description -->
            <p v-if="stimpack.description" class="text-xs text-content-tertiary line-clamp-2 leading-relaxed">{{ stimpack.description }}</p>

            <!-- Bottom: facts in quiet mono -->
            <div class="mt-auto flex items-center gap-2.5 overflow-hidden whitespace-nowrap text-[10.5px] font-mono">
              <span v-if="stimpack.is_dev" class="flex-shrink-0 text-accent">dev</span>
              <span
                v-for="tag in stimpack.tags || []"
                :key="tag"
                class="flex-shrink-0 lowercase text-content-muted"
              >{{ tag }}</span>
            </div>
          </div>
        </div>

        <div v-else class="py-8 text-center">
          <p class="mb-2 text-content-tertiary">No stimpacks yet</p>
          <p class="text-xs text-content-muted">Click <strong>Add stimpack</strong> to browse available stimpacks, or drag and drop a .md/.zip file.</p>
        </div>
      </template>
    </div>

    <!-- Stimpack menu dropdown (teleported so the modal's scroll area can't clip it) -->
    <Teleport to="body">
      <div
        v-if="menuStimpack && menuPosition"
        @mousedown.stop
        class="fixed z-menu min-w-[176px] rounded-lg border border-edge-subtle bg-surface py-1 shadow-lg"
        :style="{ top: menuPosition.top + 'px', left: menuPosition.left + 'px' }"
      >
        <div v-if="menuStimpack.is_dev" class="px-3 py-2 text-xs text-content-muted">
          Edit in dev repo
        </div>
        <button
          @click.stop="handleValidateStimpack(menuStimpack)"
          class="w-full px-3 py-2 text-left text-xs text-content hover:bg-overlay-subtle transition-colors"
        >
          Validate
        </button>
        <button
          v-if="menuStimpack.tier === 'local' && !menuStimpack.is_dev"
          @click.stop="handlePublishStimpack(menuStimpack)"
          class="w-full px-3 py-2 text-left text-xs text-content hover:bg-overlay-subtle transition-colors"
        >
          Publish to Marketplace
        </button>
        <button
          @click.stop="handleDownloadStimpackZip(menuStimpack); closeMenu()"
          class="w-full px-3 py-2 text-left text-xs text-content hover:bg-overlay-subtle transition-colors"
        >
          Download as Zip
        </button>
        <button
          v-if="!menuStimpack.is_dev"
          @click.stop="handleRemoveStimpack(menuStimpack)"
          class="w-full px-3 py-2 text-left text-xs text-red-400 hover:bg-red-500/10 transition-colors"
        >
          Remove
        </button>
      </div>
    </Teleport>

    <!-- Stimpack Library Modal -->
    <Modal
      :show="showCatalog"
      size="custom"
      custom-class="w-[920px] max-w-[92vw] h-[80vh] max-h-[820px] flex flex-col overflow-hidden"
      @close="showCatalog = false"
    >
      <template #header>
        <div class="flex items-center justify-between">
          <div>
            <h3 class="text-lg font-semibold text-content">Stimpack library</h3>
            <p class="text-xs text-content-muted mt-0.5">Browse and install community stimpacks from stimma.ai</p>
          </div>
          <button
            @click="showCatalog = false"
            class="w-8 h-8 flex items-center justify-center text-content-tertiary hover:text-content hover:bg-surface-raised rounded-lg transition-colors"
          >
            <svg class="w-icon-nav h-icon-nav" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
              <path stroke-linecap="round" stroke-linejoin="round" d="M6 18L18 6M6 6l12 12" />
            </svg>
          </button>
        </div>
      </template>

      <!-- Search + install from file -->
            <div class="px-6 pt-4 flex items-center gap-2">
              <input
                v-model="catalogSearch"
                @input="loadCatalog()"
                type="text"
                placeholder="Search stimpacks..."
                class="flex-1 px-3 py-2 text-sm bg-overlay-subtle border border-transparent rounded-md text-content placeholder:text-content-muted focus:outline-none focus:border-accent"
              />
              <label
                title="Install from a .md or .zip file..."
                class="flex-shrink-0 cursor-pointer flex items-center justify-center w-9 h-9 text-content-tertiary hover:text-content-secondary hover:bg-overlay-subtle rounded-md transition-colors"
              >
                <svg class="h-4 w-4" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
                  <path stroke-linecap="round" stroke-linejoin="round" d="M3 16.5v2.25A2.25 2.25 0 0 0 5.25 21h13.5A2.25 2.25 0 0 0 21 18.75V16.5m-13.5-9L12 3m0 0 4.5 4.5M12 3v13.5" />
                </svg>
                <input type="file" accept=".md,.zip" class="hidden" @change="handleFileUpload" />
              </label>
            </div>

            <!-- Stimpack cards grid -->
            <div class="flex-1 overflow-y-auto p-6">
              <div v-if="catalogLoading" class="flex items-center justify-center py-12">
                <div class="w-6 h-6 border-2 border-edge border-t-content-secondary rounded-full animate-spin"></div>
              </div>
              <div v-else-if="catalogStimpacks.length > 0" class="grid grid-cols-[repeat(auto-fill,minmax(340px,1fr))] gap-2.5">
                <div
                  v-for="stimpack in catalogStimpacks"
                  :key="stimpack.name"
                  class="group rounded-lg p-4 h-[140px] flex flex-col gap-2 transition-colors bg-overlay-faint hover:bg-overlay-subtle"
                >
                  <!-- Title + author + action -->
                  <div class="flex items-start gap-2.5">
                    <div class="flex-1 min-w-0">
                      <h4 class="text-content text-[14px] leading-tight font-brand font-semibold truncate">{{ stimpack.displayName || stimpack.name }}</h4>
                      <div class="mt-1.5 flex items-center gap-1.5 text-[11px] text-content-tertiary">
                        <img
                          v-if="stimpack.authorAvatarKey && !failedAvatars.has(stimpack.authorAvatarKey)"
                          :src="avatarUrl(stimpack.authorAvatarKey)"
                          alt=""
                          class="w-3.5 h-3.5 rounded-full object-cover flex-shrink-0"
                          @error="failedAvatars.add(stimpack.authorAvatarKey)"
                        />
                        <svg v-else class="w-3 h-3 flex-shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24" stroke-width="2">
                          <path stroke-linecap="round" stroke-linejoin="round" d="M16 7a4 4 0 11-8 0 4 4 0 018 0zM12 14a7 7 0 00-7 7h14a7 7 0 00-7-7z" />
                        </svg>
                        <span class="truncate">{{ stimpack.authorUsername || 'unknown' }}</span>
                      </div>
                    </div>
                    <button
                      v-if="!installedNames.has(stimpack.name)"
                      @click="handleInstallStimpack(stimpack)"
                      :disabled="installingStimpack === stimpack.name"
                      class="flex-shrink-0 px-2.5 py-1 text-[11px] font-medium text-accent hover:text-white bg-accent/10 hover:bg-accent rounded-md transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
                    >
                      {{ installingStimpack === stimpack.name ? '...' : 'Install' }}
                    </button>
                    <button
                      v-else
                      @click="handleUninstallFromCatalog(stimpack)"
                      class="flex-shrink-0 px-2.5 py-1 text-[11px] font-medium rounded-md text-red-400 hover:bg-red-500/10 transition-colors"
                    >
                      Remove
                    </button>
                  </div>

                  <!-- Description -->
                  <p class="text-xs text-content-tertiary line-clamp-2 leading-relaxed">{{ stimpack.shortDescription }}</p>

                  <!-- Bottom: facts in quiet mono -->
                  <div class="mt-auto flex items-center gap-2.5 overflow-hidden whitespace-nowrap text-[10.5px] font-mono">
                    <span v-if="stimpack.nsfw" class="flex-shrink-0 text-red-400">nsfw</span>
                    <span
                      v-for="tag in stimpack.tags || []"
                      :key="tag"
                      class="flex-shrink-0 lowercase text-content-muted"
                    >{{ tag }}</span>
                  </div>
                </div>
              </div>

              <div v-else class="text-center py-12 text-sm text-content-muted">
                {{ privacyLockdownActive
                  ? 'Browsing community stimpacks is disabled while Privacy Lockdown is on.'
                  : catalogSearch ? 'No stimpacks matching your search.' : 'No community stimpacks available yet.' }}
              </div>
            </div>
    </Modal>

    <!-- Remove Stimpack Confirmation -->
    <ConfirmModal
      :show="showRemoveConfirm"
      title="Remove Stimpack?"
      :message="pendingAction?.stimpack.tier === 'marketplace'
        ? `Remove &quot;${pendingAction?.stimpack.display_name || pendingAction?.stimpack.name}&quot;? You can re-install it from the stimpack library.`
        : `Remove &quot;${pendingAction?.stimpack.display_name || pendingAction?.stimpack.name}&quot;? This cannot be undone.`"
      confirm-text="Remove"
      @confirm="executeRemoveStimpack"
      @cancel="showRemoveConfirm = false"
    />

    <!-- Reset Confirmation -->
    <ConfirmDialog
      :show="!!pendingReset"
      title="Reset to the built-in skill?"
      :message="`Use the built-in &quot;${pendingReset?.original_display_name}&quot; again. Your version is set aside, not deleted.`"
      confirm-label="Reset"
      @confirm="executeResetOverride"
      @cancel="pendingReset = null"
    />

    <!-- Publish Confirmation -->
    <ConfirmModal
      :show="showPublishConfirm"
      title="Publish to Marketplace?"
      :message="`Publish &quot;${pendingPublish?.display_name || pendingPublish?.name}&quot; to the stimma.ai marketplace? New packs are reviewed before going live.`"
      confirm-text="Publish"
      @confirm="executePublishStimpack"
      @cancel="showPublishConfirm = false; pendingPublish = null"
    />

    <!-- Validation results: what the agent would load from this pack, plus anything that needs fixing -->
    <Modal
      :show="!!validationResult"
      size="custom"
      custom-class="w-[560px] max-w-[90vw] max-h-[80vh] flex flex-col overflow-hidden"
      @close="validationResult = null"
    >
      <template #header>
        <div class="flex items-center justify-between gap-4">
          <div class="flex min-w-0 items-center gap-2.5">
            <h3 class="truncate text-lg font-semibold text-content">{{ validationTarget?.display_name || validationTarget?.name }}</h3>
            <span
              class="shrink-0 rounded-full px-2 py-0.5 text-[10px] font-medium"
              :class="validationResult?.valid ? 'bg-green-500/15 text-green-400' : 'bg-red-500/15 text-red-400'"
            >{{ validationResult?.valid ? 'Valid' : 'Needs fixes' }}</span>
          </div>
          <button
            @click="validationResult = null"
            class="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-content-tertiary transition-colors hover:bg-surface-raised hover:text-content"
          >
            <svg class="h-icon-nav w-icon-nav" fill="none" viewBox="0 0 24 24" stroke-width="2" stroke="currentColor">
              <path stroke-linecap="round" stroke-linejoin="round" d="M6 18 18 6M6 6l12 12" />
            </svg>
          </button>
        </div>
      </template>

      <div v-if="validationResult" class="flex-1 space-y-6 overflow-y-auto px-6 py-5">
        <section v-if="validationResult.errors.length">
          <h4 class="text-xs font-semibold text-red-400">Errors</h4>
          <ul class="mt-2 space-y-1.5">
            <li v-for="(line, i) in validationResult.errors" :key="'e' + i" class="flex gap-2 text-xs text-content-secondary">
              <span class="mt-[5px] h-1.5 w-1.5 shrink-0 rounded-full bg-red-400"></span>
              <span>{{ line }}</span>
            </li>
          </ul>
        </section>

        <section v-if="validationResult.warnings.length">
          <h4 class="text-xs font-semibold text-amber-400">Warnings</h4>
          <ul class="mt-2 space-y-1.5">
            <li v-for="(line, i) in validationResult.warnings" :key="'w' + i" class="flex gap-2 text-xs text-content-secondary">
              <span class="mt-[5px] h-1.5 w-1.5 shrink-0 rounded-full bg-amber-400"></span>
              <span>{{ line }}</span>
            </li>
          </ul>
        </section>

        <template v-if="validationResult.summary">
          <section>
            <h4 class="text-xs font-semibold text-content-secondary">Pack</h4>
            <KeyValueList class="mt-1" :rows="validationSummaryRows" />
          </section>

          <section>
            <h4 class="text-xs font-semibold text-content-secondary">
              {{ validationResult.summary.skills.length === 1 ? '1 skill' : `${validationResult.summary.skills.length} skills` }}
            </h4>
            <div class="mt-1 divide-y divide-edge-subtle">
              <div
                v-for="skill in validationResult.summary.skills"
                :key="skill.name"
                class="flex items-baseline justify-between gap-4 py-2.5"
              >
                <div class="min-w-0">
                  <p class="truncate text-[13px] text-content">{{ skill.display_name || skill.name }}</p>
                  <p v-if="skill.description" class="mt-0.5 line-clamp-2 text-xs text-content-tertiary">{{ skill.description }}</p>
                </div>
                <span
                  class="shrink-0 text-right text-xs"
                  :class="skill.chat || skill.flow || skill.tool ? 'text-content-secondary' : 'text-amber-400'"
                >{{ skillAvailability(skill) }}</span>
              </div>
            </div>
          </section>
        </template>
        <p v-else class="text-xs text-content-tertiary">The loader could not read this pack, so there is nothing to show.</p>
      </div>
    </Modal>

  </div>
</template>

<script setup lang="ts">
import { flowsEnabled } from '../../../composables/useExperimentalFlows'
import { ref, reactive, computed, onMounted, onUnmounted } from 'vue'
import { useStimpacksApi, type Stimpack, type SkillOverride, type MarketplaceStimpack, type StimpackValidation, type StimpackValidationSkill } from '../../../composables/useStimpacksApi'
import { getApiBase, isDesktop } from '../../../apiConfig'
import { getCurrentProfileId } from '../../../composables/useProfile'
import { useMultiDevice } from '../../../composables/useMultiDevice'
import { addToast, reportActionError } from '../../../composables/useToasts'
import { usePrivacyLockdown } from '../../../composables/usePrivacyLockdown'
import ConfirmModal from '../../ConfirmModal.vue'
import ConfirmDialog from '../../ui/ConfirmDialog.vue'
import Modal from '../../ui/Modal.vue'
import KeyValueList, { type KeyValueRow } from '../../ui/KeyValueList.vue'

// Avatars proxy through the local backend, which attaches the Cloudflare
// Access headers dev cloud targets require — a direct cloud URL renders as a
// broken image there.
function avatarUrl(key: string): string {
  const profileId = getCurrentProfileId()
  return `${getApiBase()}/stimpack-marketplace/avatar/${key}?profile=${encodeURIComponent(profileId)}`
}

// Keys whose image failed to load (e.g. object missing from the target env's
// bucket) — fall back to the person icon instead of a broken image.
const failedAvatars = reactive(new Set<string>())

const {
  listStimpacks,
  deleteStimpack,
  uploadStimpack,
  browseMarketplace,
  installFromMarketplace,
  getStimpacksDir,
  validateStimpack,
  publishToMarketplace,
  listSkillOverrides,
  resetSkillOverride,
} = useStimpacksApi()

const { privacyLockdownActive } = usePrivacyLockdown()

// --- Local development affordances -----------------------------------------

// Opening a Finder/Explorer window needs the desktop shell; hide in plain
// browsers. A remote server's folder is on that machine, not this one.
const { isRemote } = useMultiDevice()
const canOpenFolder = computed(() => isDesktop() && !isRemote.value)

async function openStimpacksFolder() {
  if (!canOpenFolder.value) return
  try {
    const path = await getStimpacksDir()
    const { desktop } = await import('../../../desktop')
    await desktop.openPath(path)
  } catch (err) {
    console.error('Failed to open stimpacks folder:', err)
    addToast('Failed to open the stimpacks folder.', 'error')
  }
}

const validationResult = ref<StimpackValidation | null>(null)
const validationTarget = ref<Stimpack | null>(null)

const validationSummaryRows = computed<KeyValueRow[]>(() => {
  const summary = validationResult.value?.summary
  if (!summary) return []
  return [
    { key: 'name', label: 'Name', value: summary.name },
    { key: 'author', label: 'Author', value: summary.author || 'none', mono: !!summary.author },
    { key: 'version', label: 'Version', value: summary.version },
    { key: 'format', label: 'Format', value: summary.format },
    {
      key: 'lib',
      label: 'Library modules',
      value: summary.lib_modules.length ? summary.lib_modules.join(', ') : 'none',
      mono: summary.lib_modules.length > 0,
    },
  ]
})

// Where the agent is offered this skill, in plain words.
function skillAvailability(skill: StimpackValidationSkill): string {
  const places: string[] = []
  if (skill.chat) places.push('Chat')
  if (flowsEnabled.value && skill.flow) places.push('Flows')
  if (skill.tool) places.push(skill.tool_task_types ? `Tools (${skill.tool_task_types.join(', ')})` : 'Tools')
  return places.length ? places.join(' · ') : 'Not offered anywhere'
}

async function handleValidateStimpack(stimpack: Stimpack) {
  closeMenu()
  validationTarget.value = stimpack
  try {
    validationResult.value = await validateStimpack(stimpack.name)
  } catch (err) {
    console.error('Failed to validate stimpack:', err)
    addToast('Validation failed to run.', 'error')
  }
}

const showPublishConfirm = ref(false)
const pendingPublish = ref<Stimpack | null>(null)
const publishing = ref(false)

function handlePublishStimpack(stimpack: Stimpack) {
  closeMenu()
  pendingPublish.value = stimpack
  showPublishConfirm.value = true
}

async function executePublishStimpack() {
  if (!pendingPublish.value || publishing.value) return
  showPublishConfirm.value = false
  const stimpack = pendingPublish.value
  pendingPublish.value = null
  publishing.value = true
  try {
    const result = await publishToMarketplace(stimpack.name)
    const status = result.version?.status || result.moderation?.decision || 'submitted'
    if (status === 'approved') {
      addToast(`Published "${stimpack.display_name || stimpack.name}" v${result.version?.version ?? ''} to the marketplace.`, 'success')
    } else {
      addToast(`Submitted "${stimpack.display_name || stimpack.name}" — pending marketplace review.`, 'success')
    }
  } catch (err: any) {
    console.error('Failed to publish stimpack:', err)
    const detail = err?.response?.data?.detail
    addToast(detail ? `Publish failed: ${detail}` : 'Publish failed.', 'error')
  } finally {
    publishing.value = false
  }
}

// State
const loading = ref(false)
const stimpacks = ref<Stimpack[]>([])
const catalogStimpacks = ref<MarketplaceStimpack[]>([])
const showCatalog = ref(false)
const catalogLoading = ref(false)
const catalogLoaded = ref(false)
const catalogSearch = ref('')
const installingStimpack = ref<string | null>(null)
const openContextMenu = ref<string | null>(null)
const isDragging = ref(false)
const marketplaceByName = ref<Map<string, MarketplaceStimpack>>(new Map())

// Computed
const installedNames = computed(() => new Set(stimpacks.value.map(s => s.name)))

function marketplaceAuthor(stimpack: Stimpack): string {
  return marketplaceByName.value.get(stimpack.name)?.authorUsername || stimpack.marketplace_author || ''
}

function marketplaceAvatarKey(stimpack: Stimpack): string {
  const freshKey = marketplaceByName.value.get(stimpack.name)?.authorAvatarKey
  if (freshKey) return freshKey
  return stimpack.marketplace_author_avatar_key || ''
}

function handleAvatarError(key: string) {
  if (key) failedAvatars.add(key)
}

// Data loading
async function loadStimpacks() {
  loading.value = true
  try {
    stimpacks.value = await listStimpacks()
  } catch (err) {
    console.error('Failed to load stimpacks:', err)
  } finally {
    loading.value = false
  }
  void loadOverrides()
}

const overrides = ref<SkillOverride[]>([])
const pendingReset = ref<SkillOverride | null>(null)

async function loadOverrides() {
  try {
    overrides.value = await listSkillOverrides()
  } catch (err) {
    console.error('Failed to load skill overrides:', err)
    overrides.value = []
  }
}

function handleResetOverride(override: SkillOverride) {
  pendingReset.value = override
}

async function executeResetOverride() {
  const override = pendingReset.value
  pendingReset.value = null
  if (!override) return
  try {
    await resetSkillOverride(override.name)
    await loadStimpacks()
    notifyStimpacksChanged()
  } catch (err) {
    reportActionError("Couldn't reset the skill.", err)
  }
}

async function loadCatalog() {
  catalogLoading.value = true
  try {
    const result = await browseMarketplace({ q: catalogSearch.value || undefined, limit: 50 })
    catalogStimpacks.value = result.stimpacks
    const nextMarketplaceByName = new Map(marketplaceByName.value)
    for (const stimpack of result.stimpacks) {
      nextMarketplaceByName.set(stimpack.name, stimpack)
    }
    marketplaceByName.value = nextMarketplaceByName
  } catch (err) {
    console.error('Failed to load marketplace:', err)
    catalogStimpacks.value = []
  } finally {
    catalogLoading.value = false
    catalogLoaded.value = true
  }
}

// Actions
function notifyStimpacksChanged() {
  window.dispatchEvent(new CustomEvent('stimpacks-changed'))
}

async function handleInstallStimpack(stimpack: MarketplaceStimpack) {
  installingStimpack.value = stimpack.name
  try {
    await installFromMarketplace(stimpack.name)
    await loadStimpacks()
    notifyStimpacksChanged()
  } catch (err) {
    reportActionError("Couldn't install stimpack.", err)
  } finally {
    installingStimpack.value = null
  }
}

async function handleUninstallFromCatalog(stimpack: MarketplaceStimpack) {
  try {
    await deleteStimpack(stimpack.name)
    await loadStimpacks()
    notifyStimpacksChanged()
  } catch (err) {
    reportActionError("Couldn't remove stimpack.", err)
  }
}

// Confirmation state
const showRemoveConfirm = ref(false)
const pendingAction = ref<{ stimpack: Stimpack } | null>(null)

function handleRemoveStimpack(stimpack: Stimpack) {
  closeMenu()
  pendingAction.value = { stimpack }
  showRemoveConfirm.value = true
}

async function executeRemoveStimpack() {
  if (!pendingAction.value) return
  showRemoveConfirm.value = false
  const stimpack = pendingAction.value.stimpack
  pendingAction.value = null
  try {
    await deleteStimpack(stimpack.name)
    await loadStimpacks()
    notifyStimpacksChanged()
  } catch (err) {
    reportActionError("Couldn't remove stimpack.", err)
  }
}

function handleDownloadStimpackZip(stimpack: Stimpack) {
  const profileId = getCurrentProfileId()
  const url = `${getApiBase()}/settings/stimpacks/${encodeURIComponent(stimpack.name)}/download?profile=${encodeURIComponent(profileId)}`
  const a = document.createElement('a')
  a.href = url
  a.download = `${stimpack.name}.zip`
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
}

// Context menu (teleported, positioned off the card's kebab)
const menuPosition = ref<{ top: number; left: number } | null>(null)
const menuButtonRefs = new Map<string, HTMLElement>()
const menuStimpack = computed(() => stimpacks.value.find(s => s.name === openContextMenu.value) || null)

function setMenuButtonRef(name: string, el: any) {
  if (el) menuButtonRefs.set(name, el as HTMLElement)
  else menuButtonRefs.delete(name)
}

function toggleContextMenu(name: string) {
  if (openContextMenu.value === name) {
    closeMenu()
    return
  }
  const button = menuButtonRefs.get(name)
  if (button) {
    const rect = button.getBoundingClientRect()
    menuPosition.value = { top: rect.bottom + 4, left: rect.right - 176 } // right edge aligned with the button
  }
  openContextMenu.value = name
}

function closeMenu() {
  openContextMenu.value = null
  menuPosition.value = null
}

// File upload / drag-drop
async function handleFileUpload(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  await doUpload(file)
  input.value = '' // Reset so same file can be re-uploaded
}

async function handleDrop(event: DragEvent) {
  isDragging.value = false
  const file = event.dataTransfer?.files?.[0]
  if (!file) return
  const ext = file.name.split('.').pop()?.toLowerCase()
  if (ext !== 'md' && ext !== 'zip') {
    addToast('Only .md and .zip files are supported.', 'error')
    return
  }
  await doUpload(file)
}

async function doUpload(file: File) {
  try {
    await uploadStimpack(file)
    await loadStimpacks()
    notifyStimpacksChanged()
  } catch (err) {
    console.error('Failed to upload stimpack:', err)
    addToast('Failed to upload stimpack. Check the file format.', 'error')
  }
}

// Click outside handler for context menus
function handleClickOutside() {
  if (openContextMenu.value) closeMenu()
}

onMounted(() => {
  loadStimpacks()
  loadCatalog()
  document.addEventListener('mousedown', handleClickOutside)
})

onUnmounted(() => {
  document.removeEventListener('mousedown', handleClickOutside)
})
</script>
