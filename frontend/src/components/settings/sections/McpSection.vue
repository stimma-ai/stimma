<template>
  <div class="max-w-[680px]">
    <header>
      <div class="flex items-center gap-3 compact:hidden">
        <h3 class="font-brand text-xl font-semibold leading-tight text-content">MCP</h3>
        <span class="shrink-0 rounded border border-edge-subtle px-1 py-0.5 text-[10px] font-normal leading-none text-content-tertiary">Experimental</span>
      </div>
      <p class="mt-1 text-xs leading-relaxed text-content-tertiary">
        MCP (Model Context Protocol) connects Stimma to other tools and agents.
        <a href="https://docs.stimma.ai/mcp/" target="_blank" rel="noopener noreferrer" class="whitespace-nowrap text-accent-hi hover:text-accent" @click.prevent="openGuide">Learn more ↗</a>
      </p>
      <p v-if="error && !dialogOpen" role="alert" class="mt-3 text-xs text-red-400">{{ error }}</p>
    </header>

    <div class="mt-8 space-y-9">
      <McpServersBlock />

      <section aria-labelledby="mcp-agents-heading">
        <h4 id="mcp-agents-heading" class="text-xs font-semibold text-content-secondary">Agents that can use Stimma</h4>
        <div class="mt-1">
          <SettingRow label="Enable MCP server" description="Let other agents use this profile’s library and creative tools.">
            <Toggle :model-value="state.enabled" :disabled="busy || loading" label="Enable MCP server" @update:model-value="setEnabled" />
          </SettingRow>
          <template v-if="state.enabled">
            <SettingRow v-for="client in state.clients" :key="client.id" :label="client.name" data-testid="mcp-connection-row">
              <template #label><span class="block truncate">{{ client.name }}</span></template>
              <template #description>Added <span class="font-mono tabular-nums">{{ formatDate(client.created_at) }}</span></template>
              <span class="flex items-center gap-1.5 whitespace-nowrap text-xs tabular-nums text-content-tertiary">
                <template v-if="client.unlocked"><span class="h-2 w-2 shrink-0 rounded-full bg-green-500" aria-hidden="true" />Active now</template>
                <template v-else-if="client.last_used_at">{{ `Used ${formatRelative(client.last_used_at)}` }}</template>
                <template v-else>Never used</template>
              </span>
              <span class="relative" data-mcp-client-menu>
                <OverflowButton :label="`Options for ${client.name}`" aria-haspopup="menu" :aria-expanded="menuFor === client.id" @click="menuFor = menuFor === client.id ? '' : client.id" />
                <span v-if="menuFor === client.id" role="menu" class="absolute right-0 top-full z-menu mt-1 block min-w-[140px] rounded-lg border border-edge bg-surface p-1 shadow-lg">
                  <button type="button" role="menuitem" class="block w-full rounded px-2.5 py-1.5 text-left text-[13px] text-content hover:bg-overlay-subtle" @click="startRename(client)">Rename…</button>
                  <button type="button" role="menuitem" class="block w-full rounded px-2.5 py-1.5 text-left text-[13px] text-red-400 hover:bg-red-500/10" @click="startRemove(client)">Remove…</button>
                </span>
              </span>
            </SettingRow>
            <SettingRow label="Add an agent" description="Claude Code, ChatGPT, Codex or any other agent that supports MCP.">
              <Button variant="secondary" size="sm" class="w-20" aria-label="Add an agent" :disabled="busy" @click="showNamePrompt = true">Add</Button>
            </SettingRow>
          </template>
        </div>
      </section>

      <section v-if="state.enabled || state.direct?.enabled" aria-labelledby="mcp-direct-heading" data-testid="mcp-direct-settings">
        <h4 id="mcp-direct-heading" class="text-xs font-semibold text-content-secondary">Direct connections</h4>
        <div class="mt-1">
          <SettingRow label="Allow connections from other computers" :description="`Agents connect straight to ${serverName}, for every profile with its MCP server on.`">
            <Toggle :model-value="directDraft.enabled" :disabled="loading" label="Allow connections from other computers" @update:model-value="setDirect({ enabled: $event })" />
          </SettingRow>
          <template v-if="directDraft.enabled">
            <SettingRow label="Listen address" :description="onlyLocal ? `Only ${serverName} can reach this address. Choose its network address.` : 'Connections aren’t encrypted, so use a private network or a VPN such as Tailscale.'">
              <SettingsDropdown :model-value="directDraft.host" :options="addressOptions" aria-label="Listen address" quiet @update:model-value="setDirect({ host: $event })" />
            </SettingRow>
            <SettingRow label="Port">
              <input v-model="portDraft" type="text" inputmode="numeric" maxlength="5" aria-label="Port"
                class="h-control w-20 rounded-md border border-transparent bg-surface-raised px-2 text-center font-mono text-xs tabular-nums text-content outline-none focus:border-accent"
                @blur="commitPort" @keydown.enter="$event.target.blur()" @keydown.esc.stop.prevent="portDraft = String(directDraft.port)" />
            </SettingRow>
            <SettingRow v-if="state.direct?.endpoint || state.direct?.error" label="Server URL">
              <template #description>
                <span v-if="state.direct.error" role="alert" class="text-red-400" data-testid="mcp-direct-error">{{ state.direct.error }}</span>
                <span v-else class="select-text break-all font-mono" data-testid="mcp-direct-url">{{ state.direct.endpoint }}</span>
              </template>
              <Button v-if="state.direct.error" variant="secondary" size="sm" class="w-20" :disabled="applyingDirect" @click="setDirect({}, true)">Try again</Button>
              <Button v-else variant="secondary" size="sm" class="w-20" aria-label="Copy server URL" @click="copy('direct-url', state.direct.endpoint)">{{ copied === 'direct-url' ? 'Copied' : 'Copy' }}</Button>
            </SettingRow>
          </template>
        </div>
      </section>
    </div>

    <Modal :show="showNamePrompt" size="sm" @close="showNamePrompt = false">
      <template #header><h4 class="text-base font-semibold text-content">Add an agent</h4></template>
      <form class="space-y-3 px-6 py-4" @submit.prevent="connect">
        <label class="block"><span class="mb-1 block text-xs text-content-tertiary">Name</span>
          <input ref="nameInput" v-model="newName" type="text" maxlength="80" :class="field" /></label>
        <div class="flex flex-wrap gap-1.5">
          <button v-for="suggestion in suggestions" :key="suggestion" type="button" class="rounded-full border border-edge px-2.5 py-1 text-xs text-content-secondary hover:border-accent/50 hover:text-content" @click="newName = suggestion">{{ suggestion }}</button>
        </div>
        <p v-if="error" role="alert" class="text-xs text-red-400">{{ error }}</p>
      </form>
      <template #footer>
        <Button variant="secondary" @click="showNamePrompt = false">Cancel</Button>
        <Button :loading="busy" :disabled="!newName.trim()" @click="connect">Continue</Button>
      </template>
    </Modal>

    <!-- The key is shown once, so only Done closes this. -->
    <Modal :show="!!currentSetup" size="md" :close-on-backdrop="false" :close-on-esc="false">
      <template #header><h4 class="truncate text-base font-semibold text-content">Connect {{ currentSetup?.name }}</h4></template>
      <div v-if="currentSetup" class="space-y-5 px-6 py-4" data-testid="mcp-new-connection">
        <SegmentedControl v-if="state.direct?.endpoint" v-model="setupRoute" :options="ROUTES" aria-label="Connection route" />
        <div>
          <p class="text-[13px] text-content">Paste a setup request into {{ currentSetup.name }}, and it connects itself.</p>
          <Button class="mt-3" @click="copySetupRequest">{{ copied === 'request' ? 'Copied' : 'Copy setup request' }}</Button>
        </div>
        <div>
          <p class="text-xs font-semibold text-content-secondary">Or set it up by hand</p>
          <div class="mt-1">
            <SettingRow label="Server URL">
              <template #description><span class="select-text break-all font-mono">{{ serverUrl(currentSetup.connection) }}</span></template>
              <Button variant="secondary" size="sm" class="w-20" aria-label="Copy URL" @click="copy('url', serverUrl(currentSetup.connection))">{{ copied === 'url' ? 'Copied' : 'Copy' }}</Button>
            </SettingRow>
            <SettingRow label="Key">
              <template #label>Key <span class="text-content-tertiary">(bearer token)</span></template>
              <template #description><span class="select-text break-all font-mono">{{ revealed ? currentSetup.connection.credential : '••••••••••••••••' }}</span></template>
              <Button variant="ghost" size="sm" @click="revealed = !revealed">{{ revealed ? 'Hide' : 'Reveal' }}</Button>
              <Button variant="secondary" size="sm" class="w-20" aria-label="Copy key" @click="copy('key', currentSetup.connection.credential)">{{ copied === 'key' ? 'Copied' : 'Copy' }}</Button>
            </SettingRow>
          </div>
        </div>
        <p class="text-xs leading-relaxed text-content-tertiary">
          <span class="text-amber-400">The key is shown only once.</span>
          <span v-if="setupRoute === 'direct' && state.direct?.endpoint">{{ ` ${currentSetup.name} can connect whenever Stimma is running on ${serverName}.` }}</span>
          <span v-else-if="isRemote" data-testid="mcp-relay-note">{{ ` This address is on the computer you’re using. It reaches ${serverName} while the Stimma app is open.` }}</span>
          <span v-else>{{ ` ${currentSetup.name} can connect while Stimma is open.` }}</span>
        </p>
        <p v-if="error" role="alert" class="text-xs text-red-400">{{ error }}</p>
      </div>
      <template #footer><Button variant="secondary" @click="finishSetup">Done</Button></template>
    </Modal>

    <Modal :show="!!renaming" size="sm" @close="renaming = null">
      <template #header><h4 class="text-base font-semibold text-content">Rename agent</h4></template>
      <form class="space-y-3 px-6 py-4" @submit.prevent="rename">
        <label class="block"><span class="mb-1 block text-xs text-content-tertiary">Name</span>
          <input ref="renameInput" v-model="renameValue" type="text" maxlength="80" :class="field" /></label>
        <p v-if="error" role="alert" class="text-xs text-red-400">{{ error }}</p>
      </form>
      <template #footer>
        <Button variant="secondary" @click="renaming = null">Cancel</Button>
        <Button :loading="busy" :disabled="!renameValue.trim()" @click="rename">Save</Button>
      </template>
    </Modal>

    <ConfirmDialog :show="!!removing" danger title="Remove this agent?" confirm-label="Remove" :busy="busy"
      :message="`${removing?.name || 'It'} loses access to Stimma, and its key stops working.`" @confirm="disconnect" @cancel="removing = null" />
  </div>
</template>

<script setup>
import { formatDate as formatDateValue } from '../../../utils/timeFormat'
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { useLightDismiss } from '../../../composables/useLightDismiss'
import axios from 'axios'
import { getApiBase, getBackendOrigin } from '../../../apiConfig'
import { useMultiDevice } from '../../../composables/useMultiDevice'
import { desktop } from '../../../desktop'
import { copyToClipboard } from '../../../utils/clipboard'
import Button from '../../ui/Button.vue'
import ConfirmDialog from '../../ui/ConfirmDialog.vue'
import Modal from '../../ui/Modal.vue'
import OverflowButton from '../../ui/OverflowButton.vue'
import SegmentedControl from '../../ui/SegmentedControl.vue'
import SettingsDropdown from '../../ui/SettingsDropdown.vue'
import Toggle from '../../ui/Toggle.vue'
import SettingRow from '../SettingRow.vue'
import McpServersBlock from './McpServersBlock.vue'

const suggestions = ['Claude Desktop', 'Claude Code', 'ChatGPT', 'Codex', 'Cursor', 'Grok', 'OpenCode']
const ROUTES = [{ value: 'relay', label: 'Through this app' }, { value: 'direct', label: 'Direct to server' }]
const field = 'w-full rounded-md border border-edge bg-surface-raised px-3 py-2 text-sm text-content focus:border-accent focus:outline-none'

const { isRemote, activeDeviceName } = useMultiDevice()
const serverName = computed(() => (isRemote.value && activeDeviceName.value) || 'this computer')

// The URL an assistant on this machine can actually open. In the desktop app
// that is the shell's loopback proxy, which forwards to whichever install the
// window is on. Direct access uses the separately configured MCP listener.
// Outside the shell (dev, acceptance)
// the backend's own address is on this machine and works as-is.
function serverUrl(connection) {
  if (setupRoute.value === 'direct' && state.value.direct?.endpoint) return state.value.direct.endpoint
  const origin = getBackendOrigin()
  return origin && connection.path ? `${origin}${connection.path}` : connection.endpoint
}

const state = ref({ enabled: false, clients: [] })
const setupRoute = ref('relay')
// What the direct-connection rows show: the saved values, or a change on its way.
const directDraft = ref({ enabled: false, host: '127.0.0.1', port: 9194 })
const portDraft = ref('9194')
const applyingDirect = ref(false)
const onlyLocal = computed(() => ['127.0.0.1', '::1'].includes(directDraft.value.host))
const addressOptions = computed(() => {
  const options = (state.value.addresses || []).map(item => ({ value: item.host, label: item.label }))
  if (!options.some(option => option.value === directDraft.value.host)) options.push({ value: directDraft.value.host, label: `${directDraft.value.host} (unavailable)` })
  return options
})
const sameDirect = (a, b) => ['enabled', 'host', 'port'].every(key => a[key] === b?.[key])
function showDirect(direct) {
  // A port that is still being typed stays as typed.
  if (portDraft.value === String(directDraft.value.port)) portDraft.value = String(direct.port)
  directDraft.value = { enabled: direct.enabled, host: direct.host, port: direct.port }
}
// Changes apply at once, one request at a time: one made while another is being
// applied goes out right after it.
async function setDirect(change, retry = false) {
  directDraft.value = { ...directDraft.value, ...change }
  if (applyingDirect.value || (!retry && sameDirect(directDraft.value, state.value.direct))) return
  applyingDirect.value = true
  error.value = ''
  try {
    let sent
    do {
      sent = directDraft.value
      ++refreshVersion
      const { data } = await axios.put(`${getApiBase()}/mcp/direct`, sent)
      ++refreshVersion
      state.value.direct = data
    } while (!sameDirect(sent, directDraft.value))
    if (!state.value.direct.endpoint) setupRoute.value = 'relay'
  } catch {
    error.value = 'Could not change direct connections. Check that Stimma is running and try again.'
    portDraft.value = String(directDraft.value.port)
    if (state.value.direct) showDirect(state.value.direct)
  } finally { applyingDirect.value = false }
}
function commitPort() {
  const port = Number(portDraft.value)
  if (!Number.isInteger(port) || port < 1024 || port > 65535) {
    portDraft.value = String(directDraft.value.port)
    error.value = 'Choose a port from 1024 to 65535.'
    return
  }
  portDraft.value = String(port)
  setDirect({ port })
}
const error = ref('')
const busy = ref(false)
const loading = ref(true)
const currentSetup = ref(null)
const copied = ref('')
watch(setupRoute, () => { copied.value = '' })
const revealed = ref(false)
const showNamePrompt = ref(false)
const newName = ref('')
const nameInput = ref(null)
const renaming = ref(null)
const renameValue = ref('')
const renameInput = ref(null)
const menuFor = ref('')
const removing = ref(null)
// An error shows where the person is looking: in the open dialog, or on the page.
const dialogOpen = computed(() => Boolean(showNamePrompt.value || currentSetup.value || renaming.value))
let timer
let copiedTimer
let disposed = false
let refreshVersion = 0

watch(showNamePrompt, async open => {
  if (!open) return
  error.value = ''
  newName.value = suggestions.find(s => !state.value.clients.some(c => c.name === s)) || ''
  await nextTick()
  nameInput.value?.focus()
  nameInput.value?.select()
})

async function refresh() {
  const version = ++refreshVersion
  const { data } = await axios.get(`${getApiBase()}/mcp/settings`)
  if (disposed || version !== refreshVersion) return
  if (data.direct) showDirect(data.direct)
  state.value = data
  if (!data.direct?.endpoint) setupRoute.value = 'relay'
  if (currentSetup.value && !data.clients.some(client => client.id === currentSetup.value.id)) {
    currentSetup.value = null
  }
}
async function perform(fn) {
  if (busy.value) return
  busy.value = true
  ++refreshVersion
  error.value = ''
  try { await fn(); await refresh() }
  catch { error.value = 'Could not update this connection. Check that Stimma is running and try again.' }
  finally { busy.value = false }
}
function setEnabled(enabled) {
  revealed.value = false
  menuFor.value = ''
  return perform(() => axios.put(`${getApiBase()}/mcp/settings`, { enabled }))
}
function startRemove(client) {
  menuFor.value = ''
  removing.value = client
}
async function disconnect() {
  const { id } = removing.value
  await perform(() => axios.delete(`${getApiBase()}/mcp/clients/${id}`))
  removing.value = null
}
function connect() {
  const name = newName.value.trim()
  if (!name || !state.value.enabled) return
  return perform(async () => {
    const { data } = await axios.post(`${getApiBase()}/mcp/clients`, { name })
    if (disposed) return
    currentSetup.value = data
    setupRoute.value = state.value.direct?.endpoint ? 'direct' : 'relay'
    revealed.value = false
    copied.value = ''
    showNamePrompt.value = false
  })
}
function finishSetup() {
  currentSetup.value = null
  revealed.value = false
  copied.value = ''
  error.value = ''
}
async function startRename(client) {
  menuFor.value = ''
  error.value = ''
  renaming.value = client
  renameValue.value = client.name
  await nextTick()
  renameInput.value?.focus()
  renameInput.value?.select()
}
function rename() {
  const name = renameValue.value.trim()
  const client = renaming.value
  if (!name || !client) return
  return perform(async () => {
    await axios.patch(`${getApiBase()}/mcp/clients/${client.id}`, { name })
    renaming.value = null
  })
}
async function copy(field, value) {
  error.value = ''
  if (await copyToClipboard(value)) {
    copied.value = field
    clearTimeout(copiedTimer)
    copiedTimer = setTimeout(() => { copied.value = '' }, 3000)
  } else {
    error.value = field === 'request'
      ? 'Could not copy the request. Copy the URL and key below to give the connection details to your agent.'
      : field === 'key' ? 'Could not copy. Reveal the key to select and copy it manually.' : 'Could not copy. Select the URL and copy it manually.'
  }
}
function copySetupRequest() {
  const connection = currentSetup.value?.connection
  if (!connection) return
  return copy('request', `Set up Stimma as an MCP server for yourself on this computer.
Use your personal configuration and preserve my existing settings.

Server name: stimma
Transport: Streamable HTTP
Server URL: ${serverUrl(connection)}
Authorization header: Bearer ${connection.credential}

Tell me when it’s ready and whether I need to start a new session.
Setup guide: https://docs.stimma.ai/mcp/`)
}
async function openGuide() {
  try { await desktop.openExternal('https://docs.stimma.ai/mcp/') }
  catch { error.value = 'Could not open the guide. Visit docs.stimma.ai/mcp for setup instructions.' }
}
function formatDate(iso) {
  if (!iso) return ''
  return formatDateValue(iso, { year: 'always' })
}
function formatRelative(iso) {
  const seconds = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000)
  if (seconds < 60) return 'just now'
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes} min ago`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours} hr ago`
  const days = Math.floor(hours / 24)
  if (days === 1) return 'yesterday'
  if (days < 7) return `${days} days ago`
  return formatDate(iso)
}
// Each row's button and menu count as inside, so the buttons toggle and switch.
useLightDismiss({
  isOpen: () => !!menuFor.value,
  inside: () => [],
  insideSelector: '[data-mcp-client-menu]',
  close: () => { menuFor.value = '' },
})
onMounted(async () => {
  try { await refresh() }
  catch { error.value = 'Could not load MCP settings. Reopen this page to try again.' }
  finally { loading.value = false }
  if (!disposed) timer = setInterval(() => { if (!busy.value && !applyingDirect.value) refresh().catch(() => {}) }, 10000)
})
onUnmounted(() => { disposed = true; clearInterval(timer); clearTimeout(copiedTimer) })
</script>
