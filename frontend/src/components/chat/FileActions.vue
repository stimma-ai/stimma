<template>
  <div class="flex items-center gap-0.5">
    <IconButton title="Attach to reply" aria-label="Attach to reply" @click="$emit('attach')"><PaperClipIcon class="w-4 h-4" /></IconButton>
    <IconButton v-if="canSaveFileToLibrary(file)" title="Save to library" aria-label="Save to library" @click="$emit('save')"><ArrowUpTrayIcon class="w-4 h-4" /></IconButton>
    <IconButton v-if="showPrint" title="Print" aria-label="Print" :disabled="busy" @click="run(printFile, `Couldn't print ${file.name}.`)"><PrinterIcon class="w-4 h-4" /></IconButton>
    <IconButton v-if="showShare" title="Share" aria-label="Share" :disabled="busy" @click="share"><ShareIcon class="w-4 h-4" /></IconButton>
    <IconButton v-if="showOpen" :title="openLabel" :aria-label="openLabel" :disabled="busy" @click="open"><ArrowTopRightOnSquareIcon class="w-4 h-4" /></IconButton>
    <IconButton title="Download" aria-label="Download" @click="downloadUrl(url, file.name)"><ArrowDownTrayIcon class="w-4 h-4" /></IconButton>
  </div>
</template>
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import axios from 'axios'
import { PaperClipIcon, ArrowUpTrayIcon, ArrowDownTrayIcon, PrinterIcon, ShareIcon, ArrowTopRightOnSquareIcon } from '@heroicons/vue/24/outline'
import IconButton from '../ui/IconButton.vue'
import { useDesktopDownload } from '../../composables/useDesktopDownload'
import { reportActionError } from '../../composables/useToasts'
import { canSaveFileToLibrary, type WorkspaceFile } from '../../utils/fileRefs'
import { desktop } from '../../desktop'
import { isMobileShell } from '../../desktop/mobileBridge'
import { canOpenFile, canPrintFile, canShareFile, openFile, printFile, shareFile } from '../../utils/fileHandoff'

const props = defineProps<{ url: string; file: WorkspaceFile }>()
defineEmits<{ attach: []; save: [] }>()
const { downloadUrl } = useDesktopDownload()

const inBrowser = desktop.kind === 'browser'
const showOpen = computed(() => canOpenFile(props.file.name))
const showPrint = computed(() => canPrintFile(props.file.name, props.file.mime))
const openLabel = isMobileShell() ? 'Open in another app' : 'Open'

// A browser shares only from the click itself, so the file is fetched ahead
// of it, and the button shows only once the browser says it can share it.
// Large files stay download-only rather than being fetched just in case.
const BROWSER_SHARE_LIMIT = 20 * 1024 * 1024
const browserShareFile = ref<File | null>(null)
watch(() => props.url, (url, _old, onCleanup) => {
  browserShareFile.value = null
  if (!inBrowser || !canShareFile() || !(props.file.size <= BROWSER_SHARE_LIMIT)) return
  const request = new AbortController()
  onCleanup(() => request.abort())
  axios.get(url, { responseType: 'blob', signal: request.signal }).then(({ data }) => {
    const file = new File([data as Blob], props.file.name, { type: (data as Blob).type || props.file.mime || '' })
    if (!request.signal.aborted && canShareFile(file)) browserShareFile.value = file
  }).catch(() => { /* Share simply stays hidden. */ })
}, { immediate: true })
const showShare = computed(() => inBrowser ? browserShareFile.value !== null : canShareFile())

function share() {
  if (inBrowser) {
    const file = browserShareFile.value
    if (file) navigator.share({ files: [file] }).catch((error) => {
      if (error?.name !== 'AbortError') reportActionError(`Couldn't share ${props.file.name}.`, error)
    })
    return
  }
  void run(shareFile, `Couldn't share ${props.file.name}.`)
}

function open() {
  if (inBrowser) {
    // The file's own address keeps the server's sandbox on it; a copy made
    // here would run with the app's own origin.
    const inline = new URL(props.url, window.location.href)
    inline.searchParams.delete('download')
    window.open(inline.href, '_blank', 'noopener')
    return
  }
  void run(openFile, `Couldn't open ${props.file.name}.`)
}

const busy = ref(false)
async function run(
  action: (blob: Blob, filename: string, dragGeneration?: number) => Promise<unknown>,
  failure: string,
) {
  if (busy.value) return
  busy.value = true
  // The file clicked, even if the stage moves on to another while it loads.
  const url = props.url
  const name = props.file.name
  try {
    const dragGeneration =
      !inBrowser && !isMobileShell() && typeof desktop.getDragCacheGeneration === 'function'
        ? await desktop.getDragCacheGeneration()
        : undefined
    const response = await axios.get(url, {
      responseType: 'blob',
      headers: { 'Cache-Control': 'no-store' },
    })
    await action(response.data, name, dragGeneration)
  } catch (error: any) {
    reportActionError(error?.message?.includes('phone export limit') ? error.message : failure, error)
  } finally {
    busy.value = false
  }
}
</script>
