import { createApp, h, ref } from 'vue'
import ContactSheetViewer from '../../src/components/sheets/ContactSheetViewer.vue'
import { MediaImage } from '../../src/components/media'
import { preloadDragPreview } from '../../src/composables/useDragPreview'
import { teardownMediaElement } from '../../src/composables/useMediaPlayback'
import '../../src/style.css'

const shown = ref('')
createApp({
  render: () => h('div', { style: 'height: 800px' },
    shown.value === 'sheet' ? [h(ContactSheetViewer, { mediaId: 50 })]
      : shown.value === 'picture' ? [h(MediaImage, { mediaId: 1, fileHash: 'left', style: 'width: 200px; height: 200px' })] : []),
}).mount('#app')
;(window as any).thumbs = { show: (value: string) => { shown.value = value }, preloadDragPreview, teardownMediaElement }
