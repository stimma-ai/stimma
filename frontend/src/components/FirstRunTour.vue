<template>
  <Coachmark
    v-if="isActive && currentStep"
    ref="coachmark"
    :target="anchorEl"
    :content-key="currentStep.id"
    @lost="nextStep"
  >
    <div class="text-[13px] font-semibold text-content mb-1">{{ currentStep.title }}</div>
    <div class="text-[12.5px] leading-relaxed text-content-secondary mb-3">
      {{ currentStep.body }}
      <template v-if="currentStep.links?.length">
        You can also find us on
        <template v-for="(link, i) in currentStep.links" :key="link.path">
          <button
            @click="openCommunityLink(link.path)"
            class="text-blue-400 hover:text-blue-300 underline underline-offset-2 bg-transparent border-none p-0 cursor-pointer text-[12.5px]"
          >{{ link.label }}</button><span v-if="i < currentStep.links.length - 1"> and </span>
        </template>.
      </template>
    </div>
    <div class="flex items-center justify-between">
      <div class="flex gap-1.5">
        <div
          v-for="(s, i) in activeSteps"
          :key="s.id"
          class="w-[5px] h-[5px] rounded-full transition-colors"
          :class="i === stepIndex ? 'bg-accent-hi' : 'bg-overlay-strong'"
        />
      </div>
      <div class="flex items-center gap-1.5">
        <button
          @click="endTour('dismissed')"
          class="px-2 py-1 rounded-md text-xs text-content-tertiary hover:text-content hover:bg-overlay-subtle border-none bg-transparent cursor-pointer"
        >
          Skip
        </button>
        <button
          @click="nextStep"
          class="px-3 py-1 rounded-md text-xs font-medium text-accent-on bg-accent hover:bg-accent/90 border-none cursor-pointer"
        >
          {{ stepIndex >= activeSteps.length - 1 ? 'Done' : 'Next' }}
        </button>
      </div>
    </div>
  </Coachmark>
</template>

<script setup>
/**
 * First-run tour renderer + trigger (see useTour.js for the state model).
 *
 * Trigger: the tour starts once per session when ALL of these hold —
 *  - the backend says it's due (tour_seen_version behind, via readiness)
 *  - the setup wizard is not showing (it runs first; tour fires after any
 *    dismissal path, including "start anyway")
 *  - the folders coach mark that follows setup is not due, and was not shown
 *    this session (one coach mark right after setup, not four)
 *  - the route is home (a fresh user's landing spot)
 *  - desktop-width viewport (the sidebar is an overlay on mobile)
 * plus a settle delay so it never pops mid-transition.
 */
import { ref, computed, watch, onMounted, onBeforeUnmount, nextTick } from 'vue'
import { useRoute } from 'vue-router'
import { useTour } from '../composables/useTour'
import Coachmark from './ui/Coachmark.vue'
import { useFoldersCoachmark } from '../composables/useFoldersCoachmark'
import { useReadiness } from '../composables/useReadiness'
import { useCloudAccount } from '../composables/useCloudAccount'
import { useMultiDevice } from '../composables/useMultiDevice'
import { useViewport } from '../composables/useViewport'
import { DEVICE_COACHMARK, deviceCoachmarkStep, isDeviceCoachmarkDue, markDeviceCoachmarkSeen } from '../composables/useTour'

const SETTLE_DELAY_MS = 1000

const route = useRoute()
const { isDue, isActive, currentStep, stepIndex, activeSteps, anchorFor, startTour, nextStep, endTour } = useTour()
const { hasOtherDevices, onlineDevices } = useMultiDevice()
const { isCompact } = useViewport()
const { shouldShowPanel } = useReadiness()

const { holdsTour } = useFoldersCoachmark()
const coachmark = ref(null)
const anchorEl = ref(null)

// ── Trigger ──────────────────────────────────────────────────────────────

let startTimer = null
let deviceCoachmarkTimer = null

const canStart = computed(() =>
  isDue.value
  && !shouldShowPanel.value
  && !holdsTour.value
  && route.name === 'home'
  && !isActive.value
)

/**
 * The device coachmark rides the same glow-ring machinery but is gated
 * separately: it fires the first time this account has a serving device,
 * whenever that turns out to be, and never re-runs the first-run stops.
 */
const canStartDeviceCoachmark = computed(() =>
  hasOtherDevices.value
  && isDeviceCoachmarkDue()
  && !shouldShowPanel.value
  && !isActive.value
  && !isDue.value
)

watch(canStartDeviceCoachmark, (ok) => {
  clearTimeout(deviceCoachmarkTimer)
  if (!ok) return
  deviceCoachmarkTimer = setTimeout(() => {
    if (!canStartDeviceCoachmark.value) return
    if (isCompact.value) return
    // Anchor missing means the chip has not rendered; try again next launch
    // rather than burning the one showing.
    if (!anchorFor(DEVICE_COACHMARK.id)) return
    // Built now, not at module load: the title names the server that showed
    // up, and which one that is only becomes known when the roster arrives.
    const step = deviceCoachmarkStep(onlineDevices.value[0]?.name)
    startTour([step], { onEnd: markDeviceCoachmarkSeen })
  }, SETTLE_DELAY_MS)
}, { immediate: true })

watch(canStart, (ok) => {
  if (ok) {
    clearTimeout(startTimer)
    startTimer = setTimeout(tryStart, SETTLE_DELAY_MS)
  } else if (!isActive.value) {
    clearTimeout(startTimer)
  }
}, { immediate: true })

function tryStart() {
  if (!canStart.value) return
  if (isCompact.value) return
  // Anchors missing (layout not settled?) — one quiet retry, then leave the
  // seen-version alone so a later launch gets another chance.
  if (!startTour()) {
    clearTimeout(startTimer)
    startTimer = setTimeout(() => { if (canStart.value) startTour() }, SETTLE_DELAY_MS)
  }
}

// ── Positioning ──────────────────────────────────────────────────────────

// The bubble follows its anchor (Coachmark); a step whose anchor is gone
// (e.g. a sidebar relayout) is skipped.
watch([currentStep, isActive], async () => {
  await nextTick()
  const step = currentStep.value
  if (!step) {
    anchorEl.value = null
    return
  }
  const el = anchorFor(step.id)
  if (!el) {
    anchorEl.value = null
    nextStep()
    return
  }
  anchorEl.value = el
})

// ── Community links (feedback stop) ──────────────────────────────────────

// Same /link/* redirect scheme as Settings → Updates: the cloud owns the
// destination so an expired invite never needs an app update.
async function openCommunityLink(path) {
  const base = await useCloudAccount().ensureCloudBaseUrl()
  const url = `${base.replace(/\/$/, '')}${path}`
  try {
    const { desktop } = await import('../desktop')
    await desktop.openExternal(url)
  } catch {
    window.open(url, '_blank', 'noopener,noreferrer')
  }
}

// ── Global listeners while active ────────────────────────────────────────

function onKeydown(e) {
  if (e.key === 'Escape' && isActive.value) endTour('dismissed')
}

function onDocClick(e) {
  if (!isActive.value) return
  const bubble = coachmark.value?.bubbleEl
  if (bubble && !bubble.contains(e.target)) endTour('dismissed')
}

onMounted(() => {
  document.addEventListener('keydown', onKeydown)
  // Capture-phase click so nav clicks both navigate AND dismiss the tour.
  document.addEventListener('click', onDocClick, true)
})

onBeforeUnmount(() => {
  clearTimeout(startTimer)
  clearTimeout(deviceCoachmarkTimer)
  document.removeEventListener('keydown', onKeydown)
  document.removeEventListener('click', onDocClick, true)
})
</script>
