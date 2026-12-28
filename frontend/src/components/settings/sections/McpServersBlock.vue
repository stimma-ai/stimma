<script setup lang="ts">
// "Let Stimma use other tools": the MCP servers this profile's agent can call.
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
import ProviderRow from '../ProviderRow.vue'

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
const TRANSPORTS = [
  { value: 'http', label: 'Address' },
  { value: 'stdio', label: 'Command' },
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
    <h4 id="mcp-servers-heading" class="text-sm font-semibold text-content">Let Stimma use other tools</h4>
    <p class="mt-1 text-xs leading-relaxed text-content-tertiary">
      Connect MCP servers, and the agent in this profile can use their tools. For example, it could message your phone when work is done.
    </p>
    <p v-if="error && !open" role="alert" class="mt-3 text-sm text-red-400">{{ error }}</p>

    <div v-if="loaded" class="mt-2 divide-y divide-edge-subtle">
      <ProviderRow v-for="server in servers" :key="server.id" :name="server.name" :description="where(server)"
        description-class="font-mono text-content-tertiary" :dimmed="!server.enabled" data-testid="mcp-server-row" @click="show(server)">
        <template #icon><span class="h-2 w-2 !h-2 !w-2 rounded-full" :class="server.enabled ? 'bg-green-500' : 'bg-content-muted'" aria-hidden="true" /></template>
        <template #status><span class="tabular-nums">{{ server.enabled ? summary(server) : 'Off' }}</span></template>
      </ProviderRow>
      <ProviderRow name="Add server" description="By address, or a command that runs it" verb="Add" accent-icon data-testid="mcp-server-add" @click="startAdd">
        <template #icon>
          <svg class="h-icon-nav w-icon-nav" fill="none" viewBox="0 0 24 24" stroke-width="1.75" stroke="currentColor"><path stroke-linecap="round" d="M12 5v14M5 12h14" /></svg>
        </template>
      </ProviderRow>
    </div>

    <Modal :show="!!open && !editing" size="lg" @close="openId = ''">
      <template #header>
        <div class="flex items-center justify-between gap-4">
          <h4 class="truncate text-base font-semibold text-content">{{ open?.name }}</h4>
          <Toggle v-if="open" :model-value="open.enabled" :disabled="busy" :label="`Use ${open.name}`" @update:model-value="setEnabled(open, $event)" />
        </div>
      </template>
      <div v-if="open" class="max-h-[60vh] space-y-4 overflow-y-auto px-6 py-4" data-testid="mcp-server-details">
        <p v-if="error" role="alert" class="text-sm text-red-400">{{ error }}</p>
        <div class="flex items-start justify-between gap-4">
          <code class="min-w-0 break-all pt-1 font-mono text-xs text-content-secondary select-text">{{ where(open) }}</code>
          <Button variant="ghost" size="sm" class="shrink-0" :disabled="busy" @click="startEdit(open)">Edit</Button>
        </div>
        <div>
          <div class="flex flex-wrap items-center justify-between gap-2">
            <h5 class="text-xs font-semibold text-content-secondary">Tools</h5>
            <div class="flex items-center gap-1">
              <Button variant="ghost" size="sm" :disabled="busy || !open.tools.length" @click="setMode(open, null, 'ask')">Ask for all</Button>
              <Button variant="ghost" size="sm" :disabled="busy || !open.tools.length" @click="setMode(open, null, 'off')">Turn all off</Button>
              <Button variant="ghost" size="sm" :disabled="busy" @click="refresh(open)">Refresh</Button>
            </div>
          </div>
          <p class="mt-1 text-xs leading-relaxed text-content-tertiary">
            Ask shows you each call before it runs. Choose Allow for tools that should work while you’re away. The server wrote these descriptions.
          </p>
          <p v-if="!open.tools.length" class="mt-4 text-sm text-content-tertiary">This server has no tools.</p>
          <div class="mt-2 divide-y divide-edge-subtle">
            <div v-for="tool in open.tools" :key="tool.name" class="flex items-start justify-between gap-4 py-2.5" data-testid="mcp-tool-row">
              <div class="min-w-0">
                <p class="break-words text-[13px]" :class="tool.mode === 'off' ? 'text-content-muted' : 'text-content'">{{ tool.name }}</p>
                <p v-if="tool.description" class="mt-0.5 line-clamp-2 text-xs text-content-tertiary" :title="tool.description">{{ tool.description }}</p>
                <p v-if="tool.changed" class="mt-0.5 text-xs text-amber-400">Changed since you allowed it, so it asks again.</p>
              </div>
              <SettingsDropdown class="shrink-0" :model-value="tool.mode" :options="MODES" :disabled="busy" :aria-label="`Permission for ${tool.name}`" @update:model-value="setMode(open, tool, $event)" />
            </div>
          </div>
        </div>
      </div>
      <template #footer>
        <Button variant="danger-ghost" class="mr-auto" :disabled="busy" @click="removing = true">Remove server</Button>
        <Button @click="openId = ''">Done</Button>
      </template>
    </Modal>

    <Modal :show="!!editing" size="md" :close-on-backdrop="false" @close="busy || (editing = '')">
      <template #header><h4 class="text-base font-semibold text-content">{{ editing === 'new' ? 'Add MCP server' : `Edit ${open?.name || 'server'}` }}</h4></template>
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
          <p class="text-xs text-content-tertiary">{{ form.transport === 'http' ? 'Headers' : 'Environment variables' }}</p>
          <div v-for="(pair, index) in pairs" :key="index" class="flex items-center gap-2">
            <input v-model="pair.name" type="text" spellcheck="false" autocapitalize="off" placeholder="Name" aria-label="Name" :readonly="pair.saved" :class="[field, 'min-w-0 flex-1 font-mono']" />
            <input v-model="pair.value" type="password" autocomplete="off" :placeholder="pair.saved ? 'Saved' : 'Value'" aria-label="Value" :class="[field, 'min-w-0 flex-1 font-mono']" />
            <IconButton title="Remove" aria-label="Remove" @click="pairs.splice(index, 1)"><TrashIcon class="h-icon-nav w-icon-nav" /></IconButton>
          </div>
          <Button variant="ghost" size="sm" @click="pairs.push({ name: '', value: '', saved: false })">{{ form.transport === 'http' ? 'Add header' : 'Add variable' }}</Button>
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
