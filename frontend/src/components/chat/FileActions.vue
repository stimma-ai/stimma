<template>
  <div class="flex items-center gap-0.5">
    <IconButton title="Attach to reply" aria-label="Attach to reply" @click="$emit('attach')"><PaperClipIcon class="w-4 h-4" /></IconButton>
    <IconButton v-if="canSaveFileToLibrary(file)" title="Save to library" aria-label="Save to library" @click="$emit('save')"><ArrowUpTrayIcon class="w-4 h-4" /></IconButton>
    <IconButton v-if="showPrint" title="Print" aria-label="Print" :disabled="busy" @click="run(printFile, `Couldn't print ${file.name}.`)"><PrinterIcon class="w-4 h-4" /></IconButton>
    <IconButton v-if="showShare" title="Share" aria-label="Share" :disabled="busy" @click="run(shareFile, `Couldn't share ${file.name}.`)"><ShareIcon class="w-4 h-4" /></IconButton>
    <IconButton v-if="showOpen" :title="openLabel" :aria-label="openLabel" :disabled="busy" @click="run(openFile, `Couldn't open ${file.name}.`)"><ArrowTopRightOnSquareIcon class="w-4 h-4" /></IconButton>
    <IconButton title="Download" aria-label="Download" @click="downloadUrl(url, file.name)"><ArrowDownTrayIcon class="w-4 h-4" /></IconButton>
  </div>
</template>
<script setup lang="ts">
import { computed, ref } from 'vue'
import axios from 'axios'
import { PaperClipIcon, ArrowUpTrayIcon, ArrowDownTrayIcon, PrinterIcon, ShareIcon, ArrowTopRightOnSquareIcon } from '@heroicons/vue/24/outline'
import IconButton from '../ui/IconButton.vue'
import { useDesktopDownload } from '../../composables/useDesktopDownload'
import { reportActionError } from '../../composables/useToasts'
import { canSaveFileToLibrary, type WorkspaceFile } from '../../utils/fileRefs'
import { isMobileShell } from '../../desktop/mobileBridge'
import { canOpenFile, canPrintFile, canShareFile, openFile, printFile, shareFile } from '../../utils/fileHandoff'

const props = defineProps<{ url: string; file: WorkspaceFile }>()
defineEmits<{ attach: []; save: [] }>()
const { downloadUrl } = useDesktopDownload()

// Documents and pictures are what people open, print and pass on; code and
// archives stay download-only.
const viewable = computed(() => /^(application\/pdf|image\/)/.test(props.file.mime || '') || /\.pdf$/i.test(props.file.name))
const showOpen = computed(() => viewable.value && canOpenFile())
const showShare = computed(() => viewable.value && canShareFile())
const showPrint = computed(() => canPrintFile(props.file.name, props.file.mime))
const openLabel = isMobileShell() ? 'Open in another app' : 'Open'

const busy = ref(false)
async function run(action: (blob: Blob, filename: string) => Promise<unknown>, failure: string) {
  if (busy.value) return
  busy.value = true
  try {
    const response = await axios.get(props.url, { responseType: 'blob' })
    await action(response.data, props.file.name)
  } catch (error: any) {
    reportActionError(error?.message?.includes('phone export limit') ? error.message : failure, error)
  } finally {
    busy.value = false
  }
}
</script>
