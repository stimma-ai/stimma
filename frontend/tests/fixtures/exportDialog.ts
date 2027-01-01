import { createApp, h, ref } from 'vue'
import ExportModal from '../../src/components/ExportModal.vue'
import ToastContainer from '../../src/components/ToastContainer.vue'
import '../../src/style.css'

const params = new URLSearchParams(location.search)
const items = Array.from({ length: Number(params.get('items') ?? 6) }, (_, i) => ({
  id: i + 1, file_format: params.get('format') ?? 'png', title: `Fox ${i + 1}`, width: 1024, height: 1024,
}))
const show = ref(false)
Object.assign(window, { openExport: () => { show.value = true }, exportShown: () => show.value })

createApp({ render: () => [
  h(ExportModal, { show: show.value, mediaIds: items.map(item => item.id), mediaItems: items, onClose: () => { show.value = false } }),
  h(ToastContainer),
] }).mount('#app')
