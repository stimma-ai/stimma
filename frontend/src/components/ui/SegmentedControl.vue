<script setup lang="ts">
import type { Component } from 'vue'
// One-of-N choice (DESIGN.md §1.8 selection law): teal is action and indigo
// is a selected row/tile/chip, so a segment is neither. The selected segment
// is a neutral raised fill with primary text; the rest sit on the faint track
// in secondary text. Tabs use this same control.
// `block`: the control fills its row, segments share it equally and long
// labels truncate. An option's `count` reads after its label, quieter.
defineProps<{
  modelValue: string | number
  options: Array<{
    label: string
    value: string | number
    icon?: Component
    count?: number | string
    disabled?: boolean
    title?: string
  }>
  ariaLabel?: string
  block?: boolean
}>()

const emit = defineEmits<{ 'update:modelValue': [value: string | number] }>()
</script>

<template>
  <div
    :class="['gap-0.5 rounded-md bg-overlay-subtle p-0.5', block ? 'flex w-full' : 'inline-flex w-fit flex-wrap']"
    role="radiogroup"
    :aria-label="ariaLabel"
  >
    <button
      v-for="option in options"
      :key="option.value"
      type="button"
      role="radio"
      :aria-checked="modelValue === option.value"
      :aria-disabled="option.disabled || undefined"
      :disabled="option.disabled"
      :title="option.title"
      :data-segment="option.value"
      :class="[
        'inline-flex items-center gap-1.5 rounded px-2.5 py-1 text-xs font-medium tabular-nums transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/60',
        block ? 'flex-1 min-w-0 justify-center whitespace-nowrap px-2 coarse:py-2 coarse:text-[13px]' : '',
        option.disabled
          ? 'opacity-40 cursor-not-allowed text-content-muted'
          : modelValue === option.value
            ? 'bg-overlay-medium text-content'
            : 'text-content-secondary hover:bg-overlay-subtle hover:text-content'
      ]"
      @click="!option.disabled && emit('update:modelValue', option.value)"
    >
      <component :is="option.icon" v-if="option.icon" class="h-icon-inline w-icon-inline flex-shrink-0" />
      <span v-if="block" class="truncate">{{ option.label }}</span>
      <template v-else>{{ option.label }}</template>
      <span
        v-if="option.count != null"
        :class="['shrink-0 font-normal', modelValue === option.value ? 'text-content-secondary' : 'text-content-muted']"
      >{{ option.count }}</span>
    </button>
  </div>
</template>
