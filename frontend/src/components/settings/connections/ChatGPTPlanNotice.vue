<script setup lang="ts">
// OpenAI's brand rules ask for a notice the first time a ChatGPT plan is
// connected. It shows wherever the connection is seen until it's dismissed.
import { ref } from 'vue'
import { makeGlobalKey } from '../../../utils/storageKeys'
import { syncedStorage } from '../../../utils/workspaceStore'
import Button from '../../ui/Button.vue'

const NOTICE_KEY = makeGlobalKey('dismissed_warning', 'chatgpt_plan_notice')
const seen = ref(syncedStorage.getItem(NOTICE_KEY) === 'true')

function dismiss() {
  syncedStorage.setItem(NOTICE_KEY, 'true')
  seen.value = true
}
</script>

<template>
  <div v-if="!seen" class="flex items-center gap-4 rounded-lg border border-edge px-4 py-3" data-testid="chatgpt-plan-notice">
    <p class="min-w-0 flex-1 text-[13px] text-content">You're using your ChatGPT plan</p>
    <Button size="sm" variant="secondary" @click="dismiss">Got it</Button>
  </div>
</template>
