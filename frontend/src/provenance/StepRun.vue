<template>
  <!-- Timeline rail (§3.1 grammar): steps separate by the rail and its dots
       when history stacks; a single step renders flat — a lone dot on a rail
       would be structure separating nothing. -->
  <div class="relative">
    <div
      v-for="(node, i) in run.nodes"
      :key="node.step.key"
      class="relative"
      :class="[railed ? 'pl-4' : '', i > 0 ? 'mt-5' : '']"
      data-testid="provenance-step"
    >
      <template v-if="railed">
        <span
          v-if="i < run.nodes.length - 1 || run.fork.length"
          class="absolute left-[3px] w-[2px] bg-edge-subtle"
          :style="{ top: `${dotTop(i) + 4.5}px`, bottom: `${i < run.nodes.length - 1 ? -20 - dotTop(i + 1) : 0}px` }"
        ></span>
        <span
          class="absolute left-[-0.5px] w-[9px] h-[9px] rounded-full bg-surface border-2 border-solid border-content-tertiary"
          :style="{ top: `${dotTop(i)}px` }"
        ></span>
      </template>
      <StepItem :step="node.step" :face="faceOf(i)" :inputs="node.inputs" :prompt-labels="promptLabels" :input-size="inputSize">
        <template #actions="scope"><slot name="actions" v-bind="scope" /></template>
      </StepItem>
    </div>

    <!-- A step that took several things in: each is a branch, set in under it.
         Closed, a branch is its pictures; open, it is its own run of steps. -->
    <div v-if="run.fork.length" class="pl-4 pt-3">
      <div
        v-for="(branch, i) in run.fork"
        :key="branch.key"
        class="relative"
        :class="i === 0 ? '' : roomy(i) ? 'pt-6' : 'pt-3'"
        data-testid="provenance-branch"
      >
        <!-- The rail runs on past every branch but the last, where it turns in -->
        <template v-if="i < run.fork.length - 1">
          <span class="absolute -left-[13px] bottom-0 w-[2px] bg-edge-subtle" :style="{ top: `${railTop(i)}px` }"></span>
          <span class="absolute -left-[11px] h-[2px] w-[11px] bg-edge-subtle" :style="{ top: `${turn(i) - 2}px` }"></span>
        </template>
        <span
          v-else
          class="absolute -left-[13px] w-[13px] rounded-bl-md border-0 border-b-2 border-l-2 border-solid border-edge-subtle"
          :style="{ top: `${railTop(i)}px`, height: `${turn(i) - railTop(i)}px` }"
        ></span>

        <template v-if="branch.step && open.has(branch.key)">
          <div class="mb-1.5 flex h-4 items-center gap-2">
            <button type="button" :class="[toggleClass, 'flex-1']" aria-expanded="true" @click="toggle(branch, $event)">
              <span class="min-w-0 flex-1 truncate text-xs font-semibold text-content-secondary group-hover:text-content">{{ branch.label }}</span>
            </button>
            <!-- What the tool saw, when a preprocessor ran on this picture -->
            <PictureLinks v-if="branch.input.preview" :picture="branch.input" />
            <button type="button" :class="[toggleClass, 'mr-2 text-content-tertiary']" tabindex="-1" aria-hidden="true" @click="toggle(branch, $event)"><Caret open /></button>
          </div>
          <StepRun :run="runFrom(branch.step, index)" :index="index" nested :prompt-labels="promptLabels" :input-size="inputSize">
            <template #actions="scope"><slot name="actions" v-bind="scope" /></template>
          </StepRun>
        </template>

        <div v-else class="flex min-w-0 items-center gap-2.5">
          <div class="flex flex-shrink-0 items-center gap-1">
            <template v-for="(item, n) in branchStrip(branch, index)" :key="n">
              <StepPicture v-if="'picture' in item" :picture="item.picture" :label="n === 0 ? branch.label : item.picture.role" />
              <span v-else class="px-0.5 font-mono text-[10px] text-content-tertiary">+{{ item.more }}</span>
            </template>
          </div>
          <button v-if="branch.step" type="button" :class="[toggleClass, 'flex-1 self-stretch gap-2']" aria-expanded="false" @click="toggle(branch, $event)">
            <span class="min-w-0 flex-1">
              <span class="block truncate text-xs font-semibold text-content-secondary group-hover:text-content">{{ branch.label }}</span>
              <span class="mt-0.5 block truncate text-[10px] text-content-tertiary">{{ branch.step.prompt || branch.step.tool }}</span>
            </span>
            <Caret class="mr-2 text-content-tertiary" />
          </button>
          <div v-else class="min-w-0 flex-1">
            <div class="truncate text-xs font-semibold text-content-secondary">{{ branch.label }}</div>
            <div class="mt-0.5 flex gap-2"><PictureLinks :picture="branch.input" /></div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import PictureLinks from './PictureLinks.vue'
import StepItem from './StepItem.vue'
import StepPicture from './StepPicture.vue'
import Caret from '../components/ui/Caret.vue'
import { branchStrip, runFrom, type Branch, type Run, type StepIndex } from './tree.ts'

const props = defineProps<{
  run: Run
  index: StepIndex
  /** Below the item on screen: every step leads with what it made. */
  nested?: boolean
  promptLabels?: boolean
  inputSize?: 'sm' | 'md'
}>()

const toggleClass = 'group flex min-w-0 cursor-pointer items-center rounded-md border-none bg-transparent p-0 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60'

const open = ref(new Set<string>())
async function toggle(branch: Branch, event: MouseEvent) {
  const row = (event.currentTarget as HTMLElement).closest('[data-testid="provenance-branch"]')
  if (!open.value.delete(branch.key)) open.value.add(branch.key)
  // Open and closed rows are drawn differently; focus stays on the branch.
  await nextTick()
  row?.querySelector<HTMLElement>('[aria-expanded]')?.focus({ preventScroll: true })
}

const railed = computed(() => props.nested || props.run.nodes.length > 1 || props.run.fork.length > 0)
const faceOf = (i: number) => (props.nested || i > 0 ? props.run.nodes[i].step.made ?? null : null)

// Rail geometry, in px from each block's top. A dot sits at the middle of its
// step's header: a 48px picture, or a 28px line of text.
const dotTop = (i: number) => (faceOf(i) ? 19.5 : 9.5)
const roomy = (i: number) => open.value.has(props.run.fork[i].key) || open.value.has(props.run.fork[i - 1].key)
const railTop = (i: number) => (i === 0 ? -12 : 0)
// Where the rail meets a branch: its row's middle, or its first dot below the label.
const turn = (i: number) => (i === 0 ? 0 : roomy(i) ? 24 : 12) + 25 + (open.value.has(props.run.fork[i].key) ? 22 : 0)
</script>
