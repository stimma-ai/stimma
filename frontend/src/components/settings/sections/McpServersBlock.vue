<script setup lang="ts">
// "Tools Stimma can use": the MCP servers this profile's agent can call.
// A server is added once it connects. Its token and keys go to the backend and
// never come back, so a saved one shows as "Saved" and stays unless replaced.
import axios from 'axios'
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { TrashIcon } from '@heroicons/vue/24/outline'
import { getApiBase } from '../../../apiConfig'
import { useMultiDevice } from '../../../composables/useMultiDevice'
import { parseArgs, serializeArgs } from '../../../utils/shellArgs'
import Button from '../../ui/Button.vue'
import ConfirmDialog from '../../ui/ConfirmDialog.vue'
import IconButton from '../../ui/IconButton.vue'
import Modal from '../../ui/Modal.vue'
import SegmentedControl from '../../ui/SegmentedControl.vue'
import SettingsDropdown from '../../ui/SettingsDropdown.vue'
import Toggle from '../../ui/Toggle.vue'
import SettingRow from '../SettingRow.vue'

type Mode = 'off' | 'ask' | 'allow'
interface Tool { name: string; title: string; description: string; mode: Mode; changed: boolean; fingerprint: string }
interface Server {
  id: string
  name: string
  transport: 'http' | 'stdio'
  enabled: boolean
  url: string
  command: string[]
  secrets: { token: boolean; headers: string[]; env: string[] }
  tools: Tool[]
}
interface Pair { name: string; value: string; saved: boolean }

const MODES = [
  { value: 'allow', label: 'Allow' },
  { value: 'ask', label: 'Ask' },
  { value: 'off', label: 'Off' },
]
// Allowing is a choice about one tool, so it can't be made for all of them at once.
const BULK_MODES = MODES.filter(mode => mode.value !== 'allow')
const TRANSPORTS = [
  { value: 'http', label: 'Connect to an address' },
  { value: 'stdio', label: 'Run a command' },
]
const field = 'w-full rounded-md border border-edge bg-surface-raised px-3 py-2 text-sm text-content focus:border-accent focus:outline-none'

const { isRemote, activeDeviceName } = useMultiDevice()
const host = computed(() => isRemote.value ? activeDeviceName.value : 'this computer')

const servers = ref<Server[]>([])
const loaded = ref(false)
const error = ref('')
const busy = ref(false)
const openId = ref('')
const removing = ref(false)
const open = computed(() => servers.value.find(server => server.id === openId.value) || null)

const allModes = computed(() => {
  const modes = new Set(open.value?.tools.map(tool => tool.mode))
  return modes.size === 1 ? [...modes][0] : 'mixed'
})

const editing = ref<'' | 'new' | 'change'>('')
const form = ref(blank())
const failure = ref({ message: '', output: '' })
let disposed = false

function blank() {
  return {
    name: '', transport: 'http' as 'http' | 'stdio', url: '', token: '', tokenSaved: false,
    command: '', args: '', headers: [] as Pair[], env: [] as Pair[],
  }
}
const pairs = computed(() => form.value.transport === 'http' ? form.value.headers : form.value.env)
const ready = computed(() => Boolean(form.value.name.trim()
  && (form.value.transport === 'http' ? form.value.url.trim() : form.value.command.trim())))
const pointsAtServer = computed(() => isRemote.value && /^https?:\/\/(localhost|127\.|\[::1\])/i.test(form.value.url.trim()))

const path = (id = '') => `${getApiBase()}/mcp/servers${id ? `/${id}` : ''}`

function problem(cause: any) {
  const detail = cause?.response?.data?.detail
  return { message: detail?.message || 'Stimma couldn’t do that. Try again.', output: detail?.output || '' }
}

function put(server: Server) {
  const index = servers.value.findIndex(item => item.id === server.id)
  if (index < 0) servers.value.push(server)
  else servers.value[index] = server
}

async function load() {
  try {
    const { data } = await axios.get(path())
    if (!disposed) servers.value = data.servers
  } catch {
    if (!disposed) error.value = 'Could not load your MCP servers. Reopen this page to try again.'
  } finally { loaded.value = true }
}

async function perform(action: () => Promise<any>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try { put((await action()).data) }
  catch (cause) { error.value = problem(cause).message }
  finally { busy.value = false }
}
const setEnabled = (server: Server, enabled: boolean) => perform(() => axios.patch(path(server.id), { enabled }))
const refresh = (server: Server) => perform(() => axios.post(`${path(server.id)}/refresh`))
async function setMode(server: Server, tool: Tool | null, mode: string) {
  await perform(() => axios.put(`${path(server.id)}/permissions`, { tool: tool?.name ?? null, mode, fingerprint: tool?.fingerprint || '' }))
  // The server may have changed the tool since this list was read: show it as it is now.
  if (error.value) await load()
}

function show(server: Server) {
  error.value = ''
  openId.value = server.id
}

function startAdd() {
  form.value = blank()
  failure.value = { message: '', output: '' }
  editing.value = 'new'
}

function startEdit(server: Server) {
  const saved = (names: string[]) => names.map(name => ({ name, value: '', saved: true }))
  form.value = {
    ...blank(), name: server.name, transport: server.transport, url: server.url, tokenSaved: server.secrets.token,
    command: server.command[0] || '', args: serializeArgs(server.command.slice(1)),
    headers: saved(server.secrets.headers), env: saved(server.secrets.env),
  }
  failure.value = { message: '', output: '' }
  editing.value = 'change'
}

function commandLine() {
  const command = form.value.command.trim()
  // A whole command pasted into the first field, the way server guides show it.
  if (!form.value.args.trim() && /\s/.test(command) && !/[\\"']/.test(command)) return parseArgs(command)
  return [command, ...parseArgs(form.value.args)]
}

function connectionBody() {
  const values = (list: Pair[]) => Object.fromEntries(list.filter(pair => pair.name.trim())
    .map(pair => [pair.name.trim(), pair.saved && !pair.value ? null : pair.value]))
  if (form.value.transport === 'stdio') {
    return { transport: 'stdio', command: commandLine(), env: values(form.value.env) }
  }
  return {
    transport: 'http', url: form.value.url.trim(), headers: values(form.value.headers),
    token: form.value.tokenSaved && !form.value.token ? null : form.value.token,
  }
}

async function submit() {
  if (!ready.value || busy.value) return
  busy.value = true
  failure.value = { message: '', output: '' }
  const body = { name: form.value.name.trim(), connection: connectionBody() }
  try {
    const { data } = editing.value === 'new' ? await axios.post(path(), body) : await axios.patch(path(openId.value), body)
    if (disposed) return
    put(data)
    editing.value = ''
    show(data)
  } catch (cause) { failure.value = problem(cause) }
  finally { busy.value = false }
}

async function remove() {
  if (!open.value || busy.value) return
  const { id } = open.value
  busy.value = true
  error.value = ''
  try {
    await axios.delete(path(id))
    openId.value = ''
    servers.value = servers.value.filter(server => server.id !== id)
  } catch (cause) { error.value = problem(cause).message }
  finally { busy.value = false; removing.value = false }
}

function summary(server: Server) {
  const on = server.tools.filter(tool => tool.mode !== 'off').length
  return `${on} ${on === 1 ? 'tool' : 'tools'}`
}
const where = (server: Server) => server.transport === 'http' ? server.url : serializeArgs(server.command)

onMounted(load)
onUnmounted(() => { disposed = true })
</script>

<template>
  <section aria-labelledby="mcp-servers-heading" data-testid="mcp-servers">
    <h4 id="mcp-servers-heading" class="text-xs font-semibold text-content-secondary">Tools Stimma can use</h4>
    <p v-if="error && !open" role="alert" class="mt-1 text-xs text-red-400">{{ error }}</p>

    <div v-if="loaded" class="mt-1">
      <SettingRow v-for="server in servers" :key="server.id" :label="server.name" data-testid="mcp-server-row">
        <template #label><span class="block truncate" :class="!server.enabled && 'text-content-muted'">{{ server.name }}</span></template>
        <template #description><span class="block truncate font-mono" :title="where(server)">{{ where(server) }}</span></template>
        <span class="mr-1 whitespace-nowrap text-xs tabular-nums text-content-tertiary">{{ server.enabled ? summary(server) : 'Off' }}</span>
        <Button variant="secondary" size="sm" class="w-20" :aria-label="`Manage ${server.name}`" @click="show(server)">Manage</Button>
      </SettingRow>
      <SettingRow label="Add an MCP server" description="Give this profile’s agent more tools, such as one that messages your phone.">
        <Button variant="secondary" size="sm" class="w-20" aria-label="Add an MCP server" data-testid="mcp-server-add" @click="startAdd">Add</Button>
      </SettingRow>
    </div>

    <Modal :show="!!open && !editing" size="lg" @close="openId = ''">
      <template #header>
        <div class="flex items-center justify-between gap-4">
          <h4 class="truncate text-base font-semibold text-content">{{ open?.name }}</h4>
          <Toggle v-if="open" :model-value="open.enabled" :disabled="busy" :label="`Use ${open.name}`" @update:model-value="setEnabled(open, $event)" />
        </div>
      </template>
      <div v-if="open" class="max-h-[60vh] overflow-y-auto px-6 py-3" data-testid="mcp-server-details">
        <p v-if="error" role="alert" class="py-2 text-xs text-red-400">{{ error }}</p>
        <SettingRow :label="open.transport === 'http' ? 'Address' : 'Command'" :divider="false">
          <template #description><span class="select-text break-all font-mono">{{ where(open) }}</span></template>
          <Button variant="secondary" size="sm" class="w-20" :disabled="busy" @click="startEdit(open)">Edit</Button>
        </SettingRow>
        <div class="mt-5 flex items-baseline justify-between gap-4">
          <h5 class="text-xs font-semibold text-content-secondary">Tools</h5>
          <button type="button" class="text-[11px] text-content-tertiary hover:text-content disabled:opacity-50" :disabled="busy" @click="refresh(open)">Refresh list</button>
        </div>
        <p v-if="!open.tools.length" class="py-2.5 text-[13px] text-content-tertiary">This server has no tools.</p>
        <div v-else class="mt-1">
          <SettingRow label="All tools" description="Ask shows you each call before it runs. Allow lets a tool work while you’re away.">
            <SettingsDropdown :model-value="allModes" :options="BULK_MODES" :placeholder="allModes === 'allow' ? 'Allow' : 'Mixed'" secondary :disabled="busy" aria-label="Permission for all tools" @update:model-value="setMode(open, null, $event)" />
          </SettingRow>
          <SettingRow v-for="tool in open.tools" :key="tool.name" :label="tool.name" data-testid="mcp-tool-row">
            <template #label><span class="break-words" :class="tool.mode === 'off' && 'text-content-muted'">{{ tool.name }}</span></template>
            <template v-if="tool.description || tool.changed" #description>
              <span v-if="tool.description" class="line-clamp-2" :title="tool.description">{{ tool.description }}</span>
              <span v-if="tool.changed" class="block text-amber-400">Changed since you allowed it, so it asks again.</span>
            </template>
            <SettingsDropdown :model-value="tool.mode" :options="MODES" secondary :disabled="busy" :aria-label="`Permission for ${tool.name}`" @update:model-value="setMode(open, tool, $event)" />
          </SettingRow>
        </div>
      </div>
      <template #footer>
        <Button variant="danger-ghost" class="-ml-3.5 mr-auto" :disabled="busy" @click="removing = true">Remove server</Button>
        <Button @click="openId = ''">Done</Button>
      </template>
    </Modal>

    <Modal :show="!!editing" size="md" :close-on-backdrop="false" @close="busy || (editing = '')">
      <template #header><h4 class="text-base font-semibold text-content">{{ editing === 'new' ? 'Add an MCP server' : `Edit ${open?.name || 'server'}` }}</h4></template>
      <form class="max-h-[60vh] space-y-4 overflow-y-auto px-6 py-4" data-testid="mcp-server-form" @submit.prevent="submit">
        <label class="block"><span class="mb-1 block text-xs text-content-tertiary">Name</span>
          <input v-model="form.name" type="text" maxlength="60" placeholder="Phone" :class="field" /></label>
        <SegmentedControl v-model="form.transport" :options="TRANSPORTS" aria-label="Connect by" />
        <template v-if="form.transport === 'http'">
          <label class="block"><span class="mb-1 block text-xs text-content-tertiary">Address</span>
            <input v-model="form.url" type="text" inputmode="url" spellcheck="false" autocapitalize="off" placeholder="https://example.com/mcp" :class="[field, 'font-mono']" /></label>
          <p v-if="pointsAtServer" class="text-xs text-content-tertiary">This address means {{ activeDeviceName }}, where Stimma runs, not the device you’re using.</p>
          <label class="block"><span class="mb-1 block text-xs text-content-tertiary">Token (optional)</span>
            <input v-model="form.token" type="password" autocomplete="off" :placeholder="form.tokenSaved ? 'Saved. Type to replace it.' : ''" :class="[field, 'font-mono']" /></label>
          <button v-if="form.tokenSaved" type="button" class="text-xs text-content-secondary hover:text-content" @click="form.tokenSaved = false; form.token = ''">Remove saved token</button>
        </template>
        <template v-else>
          <label class="block"><span class="mb-1 block text-xs text-content-tertiary">Command</span>
            <input v-model="form.command" type="text" spellcheck="false" autocapitalize="off" placeholder="npx" :class="[field, 'font-mono']" /></label>
          <label class="block"><span class="mb-1 block text-xs text-content-tertiary">Arguments</span>
            <input v-model="form.args" type="text" spellcheck="false" autocapitalize="off" placeholder="-y some-mcp-server" :class="[field, 'font-mono']" /></label>
          <p class="text-xs leading-relaxed text-content-tertiary">Runs on {{ host }} with your access to its files, so only add commands you trust.</p>
        </template>
        <div class="space-y-2">
          <p v-if="pairs.length" class="text-xs text-content-tertiary">{{ form.transport === 'http' ? 'Headers' : 'Environment variables' }}</p>
          <div v-for="(pair, index) in pairs" :key="index" class="flex items-center gap-2">
            <input v-model="pair.name" type="text" spellcheck="false" autocapitalize="off" placeholder="Name" aria-label="Name" :readonly="pair.saved" :class="[field, 'min-w-0 flex-1 font-mono']" />
            <input v-model="pair.value" type="password" autocomplete="off" :placeholder="pair.saved ? 'Saved' : 'Value'" aria-label="Value" :class="[field, 'min-w-0 flex-1 font-mono']" />
            <IconButton title="Remove" aria-label="Remove" @click="pairs.splice(index, 1)"><TrashIcon class="h-icon-nav w-icon-nav" /></IconButton>
          </div>
          <button type="button" class="text-xs text-content-secondary hover:text-content" @click="pairs.push({ name: '', value: '', saved: false })">{{ form.transport === 'http' ? 'Add a header' : 'Add an environment variable' }}</button>
        </div>
        <div v-if="failure.message" role="alert" class="rounded-lg bg-red-500/10 px-4 py-3" data-testid="mcp-server-failure">
          <p class="text-sm text-content">{{ failure.message }}</p>
          <pre v-if="failure.output" class="mt-2 max-h-32 overflow-auto whitespace-pre-wrap break-words font-mono text-xs text-content-secondary select-text">{{ failure.output }}</pre>
        </div>
        <button type="submit" class="hidden" aria-hidden="true" tabindex="-1" />
      </form>
      <template #footer>
        <Button variant="secondary" :disabled="busy" @click="editing = ''">Cancel</Button>
        <Button :disabled="!ready" :loading="busy" @click="submit">{{ busy ? 'Connecting…' : editing === 'new' ? 'Connect' : 'Save' }}</Button>
      </template>
    </Modal>

    <ConfirmDialog :show="removing" nested danger title="Remove this server?" confirm-label="Remove" :busy="busy"
      :message="`Stimma forgets ${open?.name || 'it'}, its token and its permissions.`" @confirm="remove" @cancel="removing = false" />
  </section>
</template>
