<template>
  <div class="flex h-full w-full">
    <ProductionViewer class="flex-1" />
  </div>
</template>

<script setup lang="ts">
// The live picture in the slideshow. Keyed by the editor, which it hands down.
import ProductionViewer from './ProductionViewer.vue'
import { provideEditor, type ProductionEditor } from './useProductionEditor'

const props = defineProps<{ editor: ProductionEditor }>()
provideEditor(props.editor)
</script>
