import { createApp, h, shallowRef } from 'vue'
import ScalableControls from '../../src/components/scalable/ScalableControls.vue'
import { controlsPreviewUrl, useScalableControls } from '../../src/composables/useScalableControls'
import '../../src/style.css'

// A two-color poster with a halftone, as one version of an asset.
function poster(mediaId: number, assetId: number, renderCost: Record<string, number>) {
  return {
    id: mediaId,
    media_id: mediaId,
    asset_id: assetId,
    file_format: 'png',
    sidecars: [{
      format: 'scalable_image.source',
      status: 'available',
      props_schema: {
        halftone: { type: 'int', display_name: 'Halftone', validation: { min: 4, max: 80 } },
        paper: { type: 'str', display_name: 'Paper', ui: { control: 'color' } },
        ink: { type: 'str', display_name: 'Ink', ui: { control: 'color' } },
      },
      props: { halftone: 14, paper: '#f4efe6', ink: '#1b1b1b' },
      palettes: [{ name: 'Night', colors: { paper: '#101010', ink: '#fafafa' } }],
      render_cost: renderCost,
    }],
  }
}

const items: Record<number, ReturnType<typeof poster>> = {
  // Versions 7 and 8 of asset 40, quick to draw.
  7: poster(7, 40, { ms: 120, width: 1200, height: 1600 }),
  8: poster(8, 40, { ms: 120, width: 1200, height: 1600 }),
  // Asset 41, slow to draw at any size.
  9: poster(9, 41, { ms: 20000, width: 1600, height: 1600 }),
}
const item = shallowRef(items[Number(new URLSearchParams(location.search).get('media')) || 7])
const saved: unknown[] = []
const controls = useScalableControls(item)
;(window as any).controls = {
  saved,
  show: (mediaId: number) => { item.value = items[mediaId] },
  // What an export asks for before it sends a file.
  save: () => controls.save(),
}

createApp({
  setup: () => () => h('div', { style: 'display: flex; gap: 16px; padding: 16px' }, [
    h('div', { style: 'width: 320px' }, [
      h(ScalableControls, { item: item.value, chatId: 5, onSaved: (result: unknown) => saved.push(result) }),
    ]),
    controlsPreviewUrl(item.value) ? h('img', { src: controlsPreviewUrl(item.value), 'data-testid': 'preview', style: 'width: 64px' }) : null,
  ]),
}).mount('#app')
