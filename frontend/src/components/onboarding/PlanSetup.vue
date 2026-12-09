<script setup lang="ts">
// A plan's sign-in, in place under the tiles. Claude and Antigravity: install
// the program if it's missing, sign in (in the browser, or in the program's
// own prompt on a server with no browser), and for Antigravity paste the code
// Google shows. ChatGPT: one browser approval, or the address pasted back on a
// server with no browser. A connected plan shows its account with Sign out.
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { PlanKind } from '../../composables/useAIConnections'
import { signInPageOpened } from '../../composables/useAIConnections'
import { usePlanSignIn } from '../../composables/usePlanSignIn'
import Button from '../ui/Button.vue'
import ProgressBar from '../ui/ProgressBar.vue'
import Spinner from '../ui/Spinner.vue'
import OpenSignInPage from '../settings/connections/OpenSignInPage.vue'
import SignInTerminal from '../settings/connections/SignInTerminal.vue'
import { PLAN_VENDORS, programFound } from '../settings/connections/planVendors'

const props = defineProps<{ kind: PlanKind }>()
const emit = defineEmits<{ connected: []; close: [] }>()

const plan = usePlanSignIn(() => props.kind)
const { store, status, connected, session, active, busy, planRefused, error } = plan
const vendor = computed(() => PLAN_VENDORS[props.kind])
const pasted = ref('')
const copied = ref(false)

type StepState = 'done' | 'now' | 'todo'
interface Step { label: string; state: StepState }

// Where a Claude or Antigravity sign-in is: 0 install, 1 sign in, 2 the code.
const at = computed(() => {
  const current = session.value
  if (!current) return programFound(status.value) ? 1 : 0
  if (current.phase === 'installing') return 0
  if (current.phase === 'waiting_for_input' && current.input) return props.kind === 'antigravity' ? 2 : 1
  return 1
})
const steps = computed<Step[]>(() => {
  const labels = props.kind === 'claude'
    ? ['Install Claude Code', store.headless ? 'Sign in to Claude' : 'Sign in to Claude in your browser']
    : ['Install Antigravity', store.headless ? 'Sign in with Google on any device' : 'Sign in with Google in your browser', 'Paste the code Google shows you']
  return labels.map((label, index) => ({ label, state: index < at.value ? 'done' : index === at.value ? 'now' : 'todo' }))
})
const phase = computed(() => {
  const current = session.value
  if (!current || !active.value) return busy.value ? 'starting' : 'idle'
  if (current.phase === 'installing') return 'install'
  if (current.terminal) return 'terminal'
  if (current.phase === 'waiting_for_input' && current.input) return 'input'
  return store.headless ? 'waiting' : 'browser'
})

async function copyLink() {
  const url = session.value?.auth_url
  if (!url) return
  try {
    await navigator.clipboard.writeText(url)
    copied.value = true
    setTimeout(() => { copied.value = false }, 2000)
  } catch { /* clipboard unavailable; the link is on screen */ }
}

function submit() {
  const text = pasted.value.trim()
  if (!text) return
  void plan.submit(text)
}

function retry() {
  pasted.value = ''
  void plan.start()
}

async function signOut() {
  if (await plan.signOut()) emit('close')
}

watch(() => session.value?.phase, (next) => {
  if (next !== 'done') return
  plan.clearSession()
  emit('connected')
})

onMounted(() => {
  if (!connected.value && !active.value) void plan.start()
})
// Closing the steps (another tile, or leaving the step) stops the attempt.
onBeforeUnmount(() => {
  if (active.value) void plan.cancel()
})
</script>

<template>
  <div class="text-[13px]" :data-testid="`plan-setup-${kind}`">
    <!-- Connected: the account, in place -->
    <div v-if="connected && status" class="flex items-center gap-3">
      <span class="h-2 w-2 shrink-0 rounded-full bg-green-500" />
      <span class="min-w-0 flex-1 truncate text-content-secondary">
        Signed in as <span class="text-content">{{ status.account || vendor.name }}</span><template v-if="status.plan"> · {{ status.plan }} plan</template>
      </span>
      <button type="button" class="text-xs text-content-tertiary transition-colors duration-150 hover:text-content disabled:opacity-50" :disabled="busy" @click="signOut">Sign out</button>
    </div>

    <!-- ChatGPT -->
    <template v-else-if="kind === 'chatgpt'">
      <div v-if="planRefused" class="flex flex-wrap items-center gap-3" data-testid="chatgpt-plan-refused">
        <span class="h-2 w-2 shrink-0 rounded-full bg-amber-400" />
        <span class="min-w-0 flex-1 text-content-secondary">OpenAI doesn't allow this ChatGPT plan to be used in other apps.</span>
        <Button size="sm" variant="secondary" :loading="busy" @click="retry">Try another account</Button>
      </div>
      <div v-else-if="phase === 'input' && session?.input" class="space-y-3">
        <div class="text-content">Sign in on any device, then paste the address you land on</div>
        <div v-if="store.headless" class="flex items-center gap-2">
          <code class="min-w-0 flex-1 truncate rounded-md bg-field px-3 py-2 font-mono text-xs text-content-secondary" :title="session.auth_url || ''">{{ session.auth_url }}</code>
          <Button size="sm" variant="secondary" @click="copyLink">{{ copied ? 'Copied' : 'Copy link' }}</Button>
        </div>
        <div v-else class="text-xs"><OpenSignInPage :url="session.auth_url" /></div>
        <div class="flex items-center gap-2">
          <input v-model="pasted" placeholder="Paste the address here" autocomplete="off" spellcheck="false" data-testid="sign-in-paste" class="min-w-0 flex-1 rounded-md bg-field px-3 py-2 font-mono text-xs text-content outline-none placeholder:text-content-muted focus-visible:ring-2 ring-accent/60" @keydown.enter="submit" />
          <Button size="sm" :disabled="!pasted.trim()" @click="submit">Connect</Button>
        </div>
        <p class="text-xs text-content-tertiary">The page won't load. Copy its address anyway.</p>
        <p v-if="session.message" class="text-xs text-red-400">{{ session.message }}</p>
      </div>
      <div v-else-if="error" class="flex flex-wrap items-center gap-3">
        <span class="min-w-0 flex-1 text-red-400">{{ error }}</span>
        <Button size="sm" variant="secondary" :loading="busy" @click="retry">Try again</Button>
      </div>
      <div v-else class="flex flex-wrap items-center gap-x-3 gap-y-1">
        <Spinner size="sm" />
        <span class="min-w-0 flex-1 text-content">{{ store.headless && session?.message ? session.message : 'Approve Stimma in your browser' }}</span>
        <span class="text-xs"><OpenSignInPage :url="session?.auth_url" /></span>
        <button type="button" class="text-xs text-content-tertiary transition-colors duration-150 hover:text-content" @click="plan.cancel(); emit('close')">Cancel</button>
      </div>
    </template>

    <!-- Claude and Antigravity -->
    <template v-else>
      <ol class="space-y-2.5">
        <li v-for="(step, index) in steps" :key="step.label" class="flex gap-3" :data-testid="`plan-step-${index}`" :data-state="step.state">
          <span
            class="mt-px flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-[11px] font-semibold"
            :class="step.state === 'done' ? 'bg-green-500 text-white' : step.state === 'now' ? 'bg-accent text-accent-on' : 'bg-overlay-subtle text-content-muted'"
          >
            <svg v-if="step.state === 'done'" class="h-3 w-3" fill="none" viewBox="0 0 24 24" stroke-width="3.2" stroke="currentColor" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="m5 13 4 4L19 7" /></svg>
            <template v-else>{{ index + 1 }}</template>
          </span>
          <div class="min-w-0 flex-1">
            <div class="flex flex-wrap items-center gap-x-3 gap-y-1" :class="step.state === 'todo' ? 'text-content-muted' : 'text-content'">
              <span class="flex-1">{{ step.label }}</span>
              <span v-if="step.state === 'now' && phase === 'browser'" class="text-xs"><OpenSignInPage :url="session?.auth_url" /></span>
              <button v-if="step.state === 'now' && !error" type="button" class="text-xs text-content-tertiary transition-colors duration-150 hover:text-content" @click="plan.cancel(); emit('close')">Cancel</button>
            </div>

            <template v-if="step.state === 'now'">
              <div v-if="error" class="mt-2 flex flex-wrap items-center gap-3 text-xs">
                <span class="min-w-0 flex-1 text-red-400">{{ error }}</span>
                <Button size="sm" variant="secondary" :loading="busy" @click="retry">Try again</Button>
              </div>
              <div v-else-if="phase === 'install' || phase === 'starting'" class="mt-2 max-w-[260px]">
                <ProgressBar :value="session?.progress ?? 0" :indeterminate="session?.progress == null" hue="bg-accent" />
              </div>
              <div v-else-if="phase === 'browser'" class="mt-1 flex items-center gap-2 text-xs text-content-tertiary"><Spinner size="sm" />Waiting for you to finish there</div>
              <div v-else-if="phase === 'waiting'" class="mt-1 flex items-center gap-2 text-xs text-content-tertiary"><Spinner size="sm" />{{ session?.message || '' }}</div>
              <div v-else-if="phase === 'terminal' && session" class="mt-2">
                <SignInTerminal :session-id="session.id" :program="vendor.program || vendor.name" :auth-url="session.auth_url" />
              </div>
              <div v-else-if="phase === 'input' && session?.input" class="mt-2 space-y-2">
                <div v-if="store.headless" class="flex items-center gap-2">
                  <code class="min-w-0 flex-1 truncate rounded-md bg-field px-3 py-2 font-mono text-xs text-content-secondary" :title="session.auth_url || ''">{{ session.auth_url }}</code>
                  <Button size="sm" variant="secondary" @click="copyLink">{{ copied ? 'Copied' : 'Copy link' }}</Button>
                </div>
                <div v-else-if="session.auth_url && !signInPageOpened(session.auth_url)" class="text-xs"><OpenSignInPage :url="session.auth_url" /></div>
                <div v-if="kind === 'claude'" class="text-xs text-content-tertiary">{{ session.input.prompt }}</div>
                <div class="flex items-center gap-2">
                  <input v-model="pasted" :placeholder="kind === 'antigravity' ? '4/0AVG7fiQ…' : ''" autocomplete="off" spellcheck="false" data-testid="sign-in-paste" class="min-w-0 flex-1 rounded-md bg-field px-3 py-2 font-mono text-xs text-content outline-none placeholder:text-content-muted focus-visible:ring-2 ring-accent/60" @keydown.enter="submit" />
                  <Button size="sm" :disabled="!pasted.trim()" @click="submit">Connect</Button>
                </div>
              </div>
            </template>
          </div>
        </li>
      </ol>
    </template>
  </div>
</template>
