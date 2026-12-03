<script setup lang="ts">
// Claude and Antigravity: one page. Not connected, one button installs the
// program if it's missing and then signs in. Models come with the connection;
// they're never chosen here.
import { computed, ref, watch } from 'vue'
import { useAIConnections, openSignInPage, errorMessage, type PlanKind } from '../../../composables/useAIConnections'
import Button from '../../ui/Button.vue'
import ProgressBar from '../../ui/ProgressBar.vue'
import Spinner from '../../ui/Spinner.vue'
import SettingRow from '../SettingRow.vue'
import ConnectionHeader from './ConnectionHeader.vue'
import SignInTerminal from './SignInTerminal.vue'
import SignInCodeSteps from './SignInCodeSteps.vue'
import { PLAN_VENDORS, accountLine, formatResetTime, programFound } from './planVendors'

const props = defineProps<{ kind: Exclude<PlanKind, 'chatgpt'> }>()
const emit = defineEmits<{ back: [] }>()

const { store, connect, cancel, submitInput, clearSession, signOut } = useAIConnections()
const vendor = computed(() => PLAN_VENDORS[props.kind])
const status = computed(() => store.connections[props.kind])
const connected = computed(() => status.value?.state === 'connected')
const session = computed(() => store.sessions[props.kind])
const active = computed(() => !!session.value && !['done', 'error', 'cancelled'].includes(session.value.phase))
const busy = ref(false)
const actionError = ref('')

const sessionError = computed(() => session.value?.phase === 'error' ? session.value.error?.message || 'Sign-in failed.' : '')
const statusError = computed(() => status.value?.state === 'error' ? status.value.error || '' : '')

async function start() {
  if (busy.value) return
  busy.value = true
  actionError.value = ''
  clearSession(props.kind)
  try {
    await connect(props.kind)
  } catch (error) {
    actionError.value = errorMessage(error, `Could not connect ${vendor.value.name}.`)
  } finally {
    busy.value = false
  }
}

async function submitCode(text: string) {
  actionError.value = ''
  try {
    await submitInput(props.kind, text)
  } catch (error) {
    actionError.value = errorMessage(error, 'That code did not work.')
  }
}

async function handleSignOut() {
  busy.value = true
  actionError.value = ''
  try {
    await signOut(props.kind)
    emit('back')
  } catch (error) {
    actionError.value = errorMessage(error, 'Could not sign out.')
  } finally {
    busy.value = false
  }
}

watch(() => session.value?.phase, (phase) => {
  if (phase === 'done') {
    clearSession(props.kind)
    emit('back')
  }
}, { immediate: true })
</script>

<template>
  <div class="max-w-[640px]" :data-testid="`connection-page-${kind}`">
    <ConnectionHeader :title="vendor.name" :icon="vendor.icon" @back="emit('back')" />

    <template v-if="connected && status">
      <div>
        <SettingRow label="Account" :description="accountLine(status)">
          <Button variant="secondary" size="sm" :loading="busy" @click="handleSignOut">Sign out</Button>
        </SettingRow>
        <SettingRow v-if="status.limit" label="Limit reached" :description="status.limit.resets_at ? `Resets at ${formatResetTime(status.limit.resets_at)}.` : ''">
          <span class="h-2 w-2 rounded-full bg-amber-400" />
        </SettingRow>
        <SettingRow v-if="status.program" :label="status.program.name || vendor.program || ''" :description="programFound(status) ? 'Your installation' : 'Updates automatically'">
          <span v-if="status.program.version" class="font-mono text-xs tabular-nums text-content-tertiary">{{ status.program.version }}</span>
        </SettingRow>
      </div>
      <p v-if="actionError" class="mt-3 text-xs text-red-400">{{ actionError }}</p>
    </template>

    <template v-else>
      <p class="text-sm text-content-secondary">Uses your {{ vendor.plan }} plan via {{ vendor.program }}.</p>
      <p v-if="programFound(status)" class="mt-1 text-xs text-content-tertiary">{{ vendor.program }} is on this computer.</p>

      <div class="mt-6">
        <Button v-if="!active" :loading="busy" data-testid="plan-sign-in" @click="start">{{ vendor.signIn }}</Button>

        <div v-else-if="session?.phase === 'installing'" class="max-w-xs">
          <p class="mb-2 text-xs text-content-secondary">Installing {{ vendor.program }}…</p>
          <ProgressBar :value="session.progress ?? 0" :indeterminate="session.progress == null" hue="bg-accent" />
        </div>

        <template v-else-if="session?.terminal">
          <p class="mb-3 text-xs text-content-secondary">Open the link on another device, sign in, and paste the code below.</p>
          <SignInTerminal :session-id="session.id" :program="vendor.program || vendor.name" :auth-url="session.auth_url" />
          <button type="button" class="mt-3 text-xs text-content-tertiary transition-colors duration-150 hover:text-content" @click="cancel(kind)">Cancel</button>
        </template>

        <template v-else-if="session?.phase === 'waiting_for_input' && session.input">
          <SignInCodeSteps
            :auth-url="session.auth_url"
            :input="session.input"
            :headless="store.headless"
            :message="session.message"
            @submit="submitCode"
            @cancel="cancel(kind)"
          />
        </template>

        <div v-else-if="!store.headless" class="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-content-secondary" data-testid="sign-in-waiting">
          <Spinner size="sm" /> Complete sign-in in your browser.
          <button v-if="session?.auth_url" type="button" class="text-content-tertiary underline underline-offset-2 hover:text-content" @click="openSignInPage(session.auth_url)">Open again</button>
          <button type="button" class="text-content-tertiary hover:text-content" @click="cancel(kind)">Cancel</button>
        </div>

        <div v-else class="flex items-center gap-2 text-xs text-content-secondary">
          <Spinner size="sm" /> {{ session?.message || '' }}
          <button type="button" class="text-content-tertiary hover:text-content" @click="cancel(kind)">Cancel</button>
        </div>
      </div>

      <p v-if="sessionError || statusError || actionError" class="mt-3 text-xs text-red-400">{{ actionError || sessionError || statusError }}</p>
    </template>
  </div>
</template>
