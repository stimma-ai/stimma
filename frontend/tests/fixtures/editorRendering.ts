import { createApp, h, KeepAlive, ref } from 'vue'
import { createRouter, createMemoryHistory } from 'vue-router'
import ExportModal from '../../src/components/ExportModal.vue'
import ImageEditorView from '../../src/views/ImageEditorView.vue'
import { editorLiveFrame } from '../../src/imageEditor/liveEditorPreview'
import '../../src/style.css'

const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/', component: ImageEditorView }] })
const active = ref(true)
const shell = ref(0)
const exporting = ref(false)
const app = createApp({ render: () => [
  h(KeepAlive, { key: shell.value }, () => active.value ? h(ImageEditorView, {
    assetId: '1', ref: instance => { if (instance) window.editorTest = instance },
  }) : null),
  h(ExportModal, { show: exporting.value, mediaIds: [2], mediaItems: [{
    id: 2, file_format: 'png', width: 240, height: 120,
    sidecars: [{ format: 'scalable_image.edits', status: 'available', physical: true,
      document_width: 144, document_height: 72, inch: 72 }],
  }] }),
] })
app.use(router)
router.push('/').then(() => app.mount('#app'))
Object.assign(window, {
  remountEditor: () => { shell.value++ },
  showEditor: (show: boolean) => { active.value = show },
  exportPrint: () => { exporting.value = true },
  unmountEditor: () => app.unmount(), editorLiveFrame,
})
