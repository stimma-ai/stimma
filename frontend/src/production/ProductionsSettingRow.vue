<template>
  <SettingRow
    label="Video timeline"
    description="Videos the assistant builds from clips open as a timeline you can play, trim and adjust. An experiment that may change or be removed."
    :divider="true"
  >
    <template #label>
      <span class="flex items-center gap-2">
        <span>Video timeline</span>
        <span class="shrink-0 rounded border border-edge-subtle px-1 py-0.5 text-[10px] font-normal leading-none text-content-tertiary">Experimental</span>
      </span>
    </template>
    <Toggle :model-value="productionsEnabled" :disabled="savingProductionsPreference" label="Video timeline" @update:model-value="update" />
  </SettingRow>
</template>

<script setup lang="ts">
import SettingRow from '../components/settings/SettingRow.vue'
import Toggle from '../components/ui/Toggle.vue'
import { reportActionError } from '../composables/useToasts'
import { productionsEnabled, savingProductionsPreference, setProductionsEnabled } from './useExperimentalProductions'

async function update(value: boolean) {
  try { await setProductionsEnabled(value) }
  catch (err) { reportActionError("Couldn't save the video timeline setting.", err) }
}
</script>
