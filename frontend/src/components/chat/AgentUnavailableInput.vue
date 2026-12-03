<template>
  <div class="flex min-h-[154px] flex-col items-center justify-center px-6 py-7 text-center sm:px-8" data-testid="agent-unavailable">
    <div class="text-sm font-semibold text-content">Stimma needs AI to work</div>
    <p class="mt-1.5 text-sm leading-5 text-content-tertiary">
      <template v-if="privacyLockdownActive">
        You need a local chat model to use the agent.
      </template>
      <template v-else>
        Connect AI to use the agent.
      </template>
    </p>

    <div class="mt-5 flex flex-wrap items-center justify-center gap-2.5">
      <Button variant="secondary" @click="openSettings('ai-services')">
        Connect AI
      </Button>
    </div>
  </div>
</template>

<script setup>
import { usePrivacyLockdown } from '../../composables/usePrivacyLockdown'
import Button from '../ui/Button.vue'

const { privacyLockdownActive } = usePrivacyLockdown()

function openSettings(section) {
  window.dispatchEvent(new CustomEvent('open-settings', { detail: section }))
}
</script>
