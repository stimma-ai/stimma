import { createApp, h, ref } from 'vue'
import ContactSheetViewer from '../../src/components/sheets/ContactSheetViewer.vue'
import VideoTransportBar from '../../src/components/media/VideoTransportBar.vue'
import { MediaImage } from '../../src/components/media'
import { preloadDragPreview } from '../../src/composables/useDragPreview'
import { enqueueThumbnail } from '../../src/composables/useThumbnailQueue'
import { teardownMediaElement } from '../../src/composables/useMediaPlayback'
import '../../src/style.css'

const shown = ref('')
const stripUrl = ref('')
const transport: any = { stripUrl, stripReady: ref(false), stripFailed: ref(false), paused: ref(true), percent: ref(0), label: ref(''), displayMode: ref('time') }
createApp({
  render: () => h('div', { style: 'height: 800px' },
    shown.value === 'sheet' ? [h(ContactSheetViewer, { mediaId: 50 })]
      : shown.value === 'picture' ? [h(MediaImage, { mediaId: 1, fileHash: 'left', style: 'width: 200px; height: 200px' })]
        : shown.value === 'scrubber' ? [h(VideoTransportBar, { transport })] : []),
}).mount('#app')
;(window as any).thumbs = { strip: (url: string) => { stripUrl.value = url }, show: (value: string) => { shown.value = value }, preloadDragPreview, teardownMediaElement, enqueueThumbnail }
