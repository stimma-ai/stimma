<script setup lang="ts">
// ChatGPT: OpenAI's sign-in for apps, straight into Stimma's own agent. OpenAI
// decides which plans can connect; nothing to install. The button's wording and the
// first-connection notice follow OpenAI's brand rules.
import { watch } from 'vue'
import { usePlanSignIn } from '../../../composables/usePlanSignIn'
import { openManageUsage } from '../../../composables/useAIConnections'
import OpenSignInPage from './OpenSignInPage.vue'
import ChatGPTPlanNotice from './ChatGPTPlanNotice.vue'
import Button from '../../ui/Button.vue'
import Spinner from '../../ui/Spinner.vue'
import SettingRow from '../SettingRow.vue'
import ModelVendorIcon from '../../models/ModelVendorIcon.vue'
import ConnectionHeader from './ConnectionHeader.vue'
import SignInCodeSteps from './SignInCodeSteps.vue'
import { PLAN_VENDORS, accountLine, formatResetTime } from './planVendors'

const emit = defineEmits<{ back: [] }>()

const { store, status, connected, session, active, busy, actionError, planRefused, error, start, submit: submitAddress, cancel, signOut, clearSession } = usePlanSignIn(() => 'chatgpt')
const vendor = PLAN_VENDORS.chatgpt

async function handleSignOut() {
  if (await signOut()) emit('back')
}

// Signed in: back to the list, which shows the connection (and OpenAI's notice
// the first time).
watch(() => session.value?.phase, (phase) => {
  if (phase !== 'done') return
  clearSession()
  emit('back')
}, { immediate: true })
</script>

<template>
  <div class="max-w-[640px]" data-testid="connection-page-chatgpt">
    <ConnectionHeader title="ChatGPT" icon="chatgpt" @back="emit('back')" />

    <template v-if="connected && status">
      <ChatGPTPlanNotice class="mb-5" />
      <div>
        <SettingRow label="Account" :description="accountLine(status)">
          <Button variant="secondary" size="sm" :loading="busy" @click="handleSignOut">Sign out</Button>
        </SettingRow>
        <SettingRow v-if="status.limit" label="Limit reached" :description="status.limit.resets_at ? `Resets at ${formatResetTime(status.limit.resets_at)}.` : ''">
          <Button v-if="status.manage_usage_url" variant="secondary" size="sm" @click="openManageUsage('chatgpt')">Manage usage</Button>
          <span v-else class="h-2 w-2 rounded-full bg-amber-400" />
        </SettingRow>
        <SettingRow v-else-if="status.manage_usage_url" label="Usage" description="Using ChatGPT plan">
          <Button variant="secondary" size="sm" @click="openManageUsage('chatgpt')">Manage usage</Button>
        </SettingRow>
      </div>
      <p v-if="actionError" class="mt-3 text-xs text-red-400">{{ actionError }}</p>
    </template>

    <template v-else>
      <p class="text-sm text-content-secondary">{{ vendor.description }}</p>

      <div v-if="planRefused" class="mt-6 flex items-start gap-3 border-b border-edge-subtle pb-4" data-testid="chatgpt-plan-refused">
        <span class="mt-1.5 h-2 w-2 shrink-0 rounded-full bg-amber-400" />
        <p class="text-[13px] text-content-secondary">OpenAI doesn't allow this ChatGPT plan to be used in other apps.</p>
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
        <SignInCodeSteps :auth-url="session.auth_url" :input="session.input" :headless="store.headless" :message="session.message" @submit="submitAddress" @cancel="cancel()" />
      </div>

      <div v-else-if="!store.headless" class="mt-6 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-content-secondary" data-testid="sign-in-waiting">
        <Spinner size="sm" /> Complete sign-in in your browser.
        <OpenSignInPage :url="session?.auth_url" />
        <button type="button" class="text-content-tertiary hover:text-content" @click="cancel()">Cancel</button>
      </div>

      <div v-else class="mt-6 flex items-center gap-2 text-xs text-content-secondary">
        <Spinner size="sm" /> {{ session?.message || '' }}
        <button type="button" class="text-content-tertiary hover:text-content" @click="cancel()">Cancel</button>
      </div>

      <p v-if="error" class="mt-3 text-xs text-red-400">{{ error }}</p>
    </template>
  </div>
</template>
