<template>
  <!-- Keep each project sub-screen (Assets/Collections/Overview/...) alive. The outer
       KeepAlive (App.vue, keyed per project) caches this layout, but the inner
       <router-view> stays reactive even while the layout is cached — so when the
       global route navigates away (e.g. to a tool) it would otherwise see "no
       nested match" and destroy the active sub-view, losing its scroll/state.
       Keep-aliving here preserves the sub-view instance so returning reactivates
       it (onActivated) instead of remounting — same behavior as the main browser. -->
  <router-view v-if="project" v-slot="{ Component }">
    <KeepAlive>
      <component :is="Component" :project="project" />
    </KeepAlive>
  </router-view>
  <!-- Phones: the header's title renames the project and its ⋯ carries
       the project's own menu, as on every other detail page. -->
  <RenameSheet :show="renameOpen" :name="project?.name || ''" label="Rename project" @close="renameOpen = false" @save="rename" />
  <ConfirmModal :show="deleteOpen" title="Delete project" :message="deleteMessage" confirm-text="Delete" @confirm="confirmDelete" @cancel="deleteOpen = false" />
</template>

<script setup>
import { computed, onMounted, provide, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useMediaApi } from '../composables/useMediaApi'
import { useProjectRoute } from '../composables/useProjectRoute'
import { useWorkingContext } from '../composables/useWorkingContext'
import { addToast } from '../composables/useToasts'
import { contextSection } from '../utils/workingContext'
import { setCompactMenu, setCompactTitle } from '../composables/useCompactChrome'
import { useProjectDeletion } from '../composables/useProjectDeletion'
import RenameSheet from '../components/compact/RenameSheet.vue'
import ConfirmModal from '../components/ConfirmModal.vue'

const route = useRoute()
const router = useRouter()
const ownId = Number(route.params.id)
const { activeProject, rememberProject, selectProject } = useWorkingContext()
const { getProject, updateProject } = useMediaApi()
const deleteProjectAndCleanUp = useProjectDeletion()
const { setLastProjectRoute } = useProjectRoute()

const project = ref(null)

provide('projectRef', project)

const renameOpen = ref(false)
const deleteOpen = ref(false)
const deleting = ref(false)
const deleteMessage = computed(() => `Delete "${project.value?.name || 'this project'}"? This cannot be undone.\n\nIts assets stay in your library. Its chats, collections, and saved views are deleted with it.`)

async function rename(name) {
  try {
    const updated = await updateProject(ownId, { name })
    project.value = { ...project.value, ...updated }
    rememberProject(updated)
  } catch { addToast('Could not rename the project.', 'warning') }
}
async function confirmDelete() {
  if (deleting.value) return
  deleting.value = true
  try {
    if (await deleteProjectAndCleanUp(ownId)) deleteOpen.value = false
  } finally { deleting.value = false }
}

async function loadProject() {
  try {
    const loaded = await getProject(ownId)
    project.value = loaded
    rememberProject(loaded)
  } catch {
    if (String(route.name || '').startsWith('project-') && Number(route.params.id) === ownId) {
      addToast('This project is no longer available.', 'warning')
      selectProject(null)
      await router.replace({ name: 'home' })
    }
  }
}

// Remember the active project sub-screen per project id so re-entering the
// project from the sidebar returns here instead of the overview redirect.
watch(
  () => [route.params.id, route.name],
  () => {
    const name = String(route.name || '')
    if (name.startsWith('project-') && route.params.id != null) {
      setLastProjectRoute(route.params.id, name)
    }
  },
  { immediate: true }
)

onMounted(loadProject)
watch(activeProject, current => {
  if (current?.id === ownId) project.value = { ...project.value, ...current }
})

// Phones: the header carries the project's name on every project screen.
// App.vue clears the title on each navigation (pre-flush); this re-applies
// it after, and follows a rename.
watch(
  () => [project.value?.name, route.fullPath],
  () => {
    if (!project.value || !String(route.name || '').startsWith('project-') || Number(route.params.id) !== ownId) return
    const section = contextSection(route.name)
    const label = { home: 'Home', browse: 'Assets', collections: 'Collections', chats: 'Chats', flows: 'Flows', 'all-tools': 'Tools' }[section] || 'Settings'
    const projectName = project.value.name || 'Name this project…'
    const openRename = () => { renameOpen.value = true }
    // Home is the project itself, so its name is the title (tap to rename); the other sections keep it as the subtitle.
    if (section === 'home') setCompactTitle(projectName, '', openRename)
    else setCompactTitle(label, projectName)
    setCompactMenu([
      { label: 'Rename', run: openRename },
      ...(route.name === 'project-settings' ? [] : [{ label: 'Settings', run: () => { router.push({ name: 'project-settings', params: { id: ownId } }) } }]),
      { label: 'Delete project', destructive: true, run: () => { deleteOpen.value = true } },
    ])
  },
  { immediate: true, flush: 'post' }
)
</script>
