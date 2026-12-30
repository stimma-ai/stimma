<template>
  <!-- Header: what it made, what made it (task glyph + tool), when; step
       actions on the right. The step on screen has no picture of its own. -->
  <div class="flex items-center min-w-0" :class="face ? 'gap-2.5' : 'gap-1.5 min-h-7'">
    <StepPicture v-if="face" :picture="face" :label="step.tool" />
    <div class="min-w-0" :class="face ? '' : 'flex items-center gap-1.5'">
      <div class="flex items-center gap-1.5 min-w-0">
        <StepIcon v-if="step.icon" :icon="step.icon" class="w-3.5 h-3.5 flex-shrink-0 text-content-tertiary" />
        <span class="text-[13px] font-semibold text-content truncate">{{ step.tool }}</span>
      </div>
      <div v-if="step.date || face" class="flex items-baseline gap-2 flex-shrink-0" :class="face ? 'mt-0.5' : ''">
        <Tip v-if="step.date" :text="formatDateTime(step.date)">
          <span class="font-mono tabular-nums text-[10px] text-content-muted flex-shrink-0" :class="face ? '' : 'ml-0.5'">
            {{ (step.imported ? 'imported ' : '') + formatRelativeTime(step.date) }}
          </span>
        </Tip>
        <PictureLinks v-if="face" :picture="face" />
      </div>
    </div>
    <div class="flex-1"></div>
    <slot name="actions" :step="step" />
  </div>

  <div class="mt-1.5 space-y-2.5">
    <!-- A remix reused these settings; it was not an input, so it says so here -->
    <div v-if="step.remixOf" class="flex items-center justify-between gap-3" data-testid="provenance-remix-of">
      <span class="text-xs text-content-tertiary">Remix of</span>
      <StepPicture :picture="step.remixOf" label="Remix of" small />
    </div>

    <ProvenanceInputs :inputs="inputs" :size="inputSize" />

    <!-- What the editor did, when this step came out of the editor -->
    <EditSteps :steps="step.editSteps" />

    <!-- The prompt the image was made from; when it was written differently
         (typed, filled in, improved), each version on a small rail. -->
    <PromptStages
      :prompt="step.prompt"
      :typed="step.originalPrompt"
      :filled="step.filledPrompt"
      :detail="step.detail"
      :improved="step.improved"
      :label="promptLabels ? 'Prompt' : ''"
    />
    <PromptBlock :text="step.negativePrompt" label="Negative prompt" />

    <!-- Params, chain and LoRAs: ONE KeyValueList so the hairline between
         groups exists (adjacent lists drop the rule at the seam). -->
    <KeyValueList :rows="step.facts" />

    <button
      v-if="step.rawMetadata && host.openRawMetadata"
      type="button"
      class="flex w-full items-center justify-between bg-transparent border-none p-0 text-xs text-content-tertiary cursor-pointer hover:text-content transition-colors duration-150"
      @click="host.openRawMetadata(step.rawMetadata)"
    >
      <span>External metadata</span>
      <ChevronRightIcon class="w-3 h-3" />
    </button>
  </div>
</template>

<script setup lang="ts">
import { ChevronRightIcon } from '@heroicons/vue/24/outline'
import EditSteps from './EditSteps.vue'
import PictureLinks from './PictureLinks.vue'
import PromptBlock from './PromptBlock.vue'
import PromptStages from './PromptStages.vue'
import ProvenanceInputs from './ProvenanceInputs.vue'
import StepIcon from './StepIcon.vue'
import StepPicture from './StepPicture.vue'
import Tip from './Tip.vue'
import KeyValueList from '../components/ui/KeyValueList.vue'
import { formatRelativeTime } from '../utils/timeFormat.js'
import { formatDateTime } from './format.ts'
import { useProvenanceHost } from './host.ts'
import type { ViewInput, ViewStep } from './types.ts'

defineProps<{
  step: ViewStep
  /** What the step made, when it isn't the item already on screen. */
  face?: ViewInput | null
  inputs: ViewInput[]
  promptLabels?: boolean
  inputSize?: 'sm' | 'md'
}>()

const host = useProvenanceHost()
</script>
