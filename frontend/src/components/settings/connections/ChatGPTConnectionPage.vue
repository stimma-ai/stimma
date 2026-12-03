<script setup lang="ts">
// ChatGPT: OpenAI's sign-in for apps, straight into Stimma's own agent. Plus
// and Pro plans only; nothing to install. The button's wording and the
// first-connection notice follow OpenAI's brand rules.
import { computed, ref, watch } from 'vue'
import { useAIConnections, openSignInPage, errorMessage } from '../../../composables/useAIConnections'
import { makeGlobalKey } from '../../../utils/storageKeys'
import { syncedStorage } from '../../../utils/workspaceStore'
import Button from '../../ui/Button.vue'
import Spinner from '../../ui/Spinner.vue'
import SettingRow from '../SettingRow.vue'
import ModelVendorIcon from '../../models/ModelVendorIcon.vue'
import ConnectionHeader from './ConnectionHeader.vue'
import SignInCodeSteps from './SignInCodeSteps.vue'
import { PLAN_VENDORS, accountLine, formatResetTime } from './planVendors'

const emit = defineEmits<{ back: [] }>()

const NOTICE_KEY = makeGlobalKey('dismissed_warning', 'chatgpt_plan_notice')
const { store, connect, cancel, submitInput, clearSession, signOut } = useAIConnections()
const vendor = PLAN_VENDORS.chatgpt
const status = computed(() => store.connections.chatgpt)
const connected = computed(() => status.value?.state === 'connected')
const session = computed(() => store.sessions.chatgpt)
const active = computed(() => !!session.value && !['done', 'error', 'cancelled'].includes(session.value.phase))
const busy = ref(false)
const actionError = ref('')
const noticeSeen = ref(syncedStorage.getItem(NOTICE_KEY) === 'true')

const planRefused = computed(() => {
  const code = session.value?.phase === 'error' ? session.value.error?.code || '' : ''
  return /plan/i.test(code)
})
const sessionError = computed(() => (
  session.value?.phase === 'error' && !planRefused.value ? session.value.error?.message || 'Sign-in failed.' : ''
))
const statusError = computed(() => status.value?.state === 'error' ? status.value.error || '' : '')

async function start() {
  if (busy.value) return
  busy.value = true
  actionError.value = ''
  clearSession('chatgpt')
  try {
    await connect('chatgpt')
  } catch (error) {
    actionError.value = errorMessage(error, 'Could not connect ChatGPT.')
  } finally {
    busy.value = false
  }
}

async function submitAddress(text: string) {
  actionError.value = ''
  try {
    await submitInput('chatgpt', text)
  } catch (error) {
    actionError.value = errorMessage(error, 'That address did not work.')
  }
}

async function handleSignOut() {
  busy.value = true
  actionError.value = ''
  try {
    await signOut('chatgpt')
    emit('back')
  } catch (error) {
    actionError.value = errorMessage(error, 'Could not sign out.')
  } finally {
    busy.value = false
  }
}

function dismissNotice() {
  syncedStorage.setItem(NOTICE_KEY, 'true')
  noticeSeen.value = true
}

watch(() => session.value?.phase, (phase) => {
  if (phase !== 'done') return
  clearSession('chatgpt')
  // The first connection stays here to show OpenAI's notice.
  if (noticeSeen.value) emit('back')
}, { immediate: true })
</script>

<template>
  <div class="max-w-[640px]" data-testid="connection-page-chatgpt">
    <ConnectionHeader title="ChatGPT" icon="chatgpt" @back="emit('back')" />

    <template v-if="connected && status">
      <div v-if="!noticeSeen" class="mb-5 flex items-center gap-4 rounded-lg border border-edge px-4 py-3" data-testid="chatgpt-plan-notice">
        <p class="min-w-0 flex-1 text-[13px] text-content">You're using your ChatGPT plan</p>
        <Button size="sm" variant="secondary" @click="dismissNotice">Got it</Button>
      </div>
      <div>
        <SettingRow label="Account" :description="accountLine(status)">
          <Button variant="secondary" size="sm" :loading="busy" @click="handleSignOut">Sign out</Button>
        </SettingRow>
        <SettingRow v-if="status.limit" label="Limit reached" :description="status.limit.resets_at ? `Resets at ${formatResetTime(status.limit.resets_at)}.` : ''">
          <span class="h-2 w-2 rounded-full bg-amber-400" />
        </SettingRow>
      </div>
      <p v-if="actionError" class="mt-3 text-xs text-red-400">{{ actionError }}</p>
    </template>

    <template v-else>
      <p class="text-sm text-content-secondary">{{ vendor.description }}</p>

      <div v-if="planRefused" class="mt-6 flex items-start gap-3 border-b border-edge-subtle pb-4" data-testid="chatgpt-plan-refused">
        <span class="mt-1.5 h-2 w-2 shrink-0 rounded-full bg-amber-400" />
        <p class="text-[13px] text-content-secondary">This ChatGPT plan isn't supported. Sign in with a Plus or Pro account.</p>
      </div>

      <div v-if="!active" class="mt-6">
        <button
          type="button"
          data-testid="plan-sign-in"
          :disabled="busy"
          class="flex items-center gap-2 rounded-md bg-content px-4 py-2.5 text-sm font-semibold text-surface transition-opacity duration-150 hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 ring-accent/60 ring-offset-1 ring-offset-surface disabled:cursor-not-allowed disabled:opacity-50 coarse:min-h-11"
          @click="start"
        >
          <ModelVendorIcon model="openai" size="sm" class="!text-surface" />
          {{ vendor.signIn }}
        </button>
      </div>

      <div v-else-if="session?.phase === 'waiting_for_input' && session.input" class="mt-6">
        <SignInCodeSteps :auth-url="session.auth_url" :input="session.input" :headless="store.headless" :message="session.message" @submit="submitAddress" @cancel="cancel('chatgpt')" />
      </div>

      <div v-else-if="!store.headless" class="mt-6 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-content-secondary" data-testid="sign-in-waiting">
        <Spinner size="sm" /> Complete sign-in in your browser.
        <button v-if="session?.auth_url" type="button" class="text-content-tertiary underline underline-offset-2 hover:text-content" @click="openSignInPage(session.auth_url)">Open again</button>
        <button type="button" class="text-content-tertiary hover:text-content" @click="cancel('chatgpt')">Cancel</button>
      </div>

      <div v-else class="mt-6 flex items-center gap-2 text-xs text-content-secondary">
        <Spinner size="sm" /> {{ session?.message || '' }}
        <button type="button" class="text-content-tertiary hover:text-content" @click="cancel('chatgpt')">Cancel</button>
      </div>

      <p v-if="sessionError || statusError || actionError" class="mt-3 text-xs text-red-400">{{ actionError || sessionError || statusError }}</p>
    </template>
  </div>
</template>
