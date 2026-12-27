import { createApp, h, provide, ref } from 'vue'
import MediaCollection from '../../src/components/chat/MediaCollection.vue'
import { CHAT_MEDIA_COLLECTIONS, useChatMediaCollections } from '../../src/composables/useChatMediaCollections'
import { useTabNavigation } from '../../src/composables/useTabNavigation'
import { useVideoTransport } from '../../src/composables/useVideoTransport'
import '../../src/style.css'

const COUNT = 80

createApp({
  setup() {
    const attachments = ref([])
    const collections = useChatMediaCollections({
      attachments,
      canAttach: () => true,
      compare: () => {},
      panelAvailable: false,
      panelItemId: ref(null),
      openPanel: () => {},
      closePanel: () => {},
    })
    provide(CHAT_MEDIA_COLLECTIONS, collections)

    const items = Array.from({ length: COUNT }, (_, index) => {
      const id = index + 1
      return {
        itemId: id,
        rows: [{
          id,
          input: { type: 'output_only' },
          output: { status: 'complete', media_id: id, file_format: 'webm' },
        }],
      }
    })

    const { enterSlideshowMode, exitSlideshowMode, slideshowActive } = useTabNavigation()

    // Separate video transport probe harness to verify debounce & idle rAF stop.
    const transportVideo = ref<HTMLVideoElement | null>(null)
    const transportPath = ref('')
    const transport = useVideoTransport({
      video: transportVideo,
      playback: () => null,
      source: () => (transportPath.value ? { filePath: transportPath.value, duration: 5 } : null),
    })

    ;(window as any).videoPerf = {
      enterSlideshowMode,
      exitSlideshowMode,
      slideshowActive,
      transportPath,
      transport,
      transportVideo,
    }

    return () => h('div', { style: 'height: 900px; overflow-y: auto', 'data-chat-scroller': '' }, [
      ...items.map((item) =>
        h('div', { key: item.itemId, style: 'margin-bottom: 16px' }, [
          h(MediaCollection, {
            rows: item.rows,
            itemId: item.itemId,
            title: `Video ${item.itemId}`,
          }),
        ]),
      ),
      h('video', { ref: transportVideo, style: 'display:none', muted: true }),
    ])
  },
}).mount('#app')
