<script setup lang="ts">
// "Open again" once the sign-in page is open. In a browser tab the page can
// only open from a click (popup blockers), so until then this is a button.
import { openSignInPage, signInPageOpened } from '../../../composables/useAIConnections'
import Button from '../../ui/Button.vue'

defineProps<{ url: string | null | undefined }>()
</script>

<template>
  <template v-if="url">
    <button v-if="signInPageOpened(url)" type="button" class="text-content-tertiary underline underline-offset-2 hover:text-content" @click="openSignInPage(url)">Open again</button>
    <Button v-else size="sm" data-testid="open-sign-in-page" @click="openSignInPage(url)">Open sign-in page</Button>
  </template>
</template>
