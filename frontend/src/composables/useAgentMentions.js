import { computed, nextTick, ref, useId, watch } from 'vue'
import { useAvailableModels } from './useAvailableModels'

// Keep mentions in the draft as plain text, with the provider's full model ID.
// The main chat's picker never changes, even when several models are mentioned.
export function useAgentMentions(textarea, enabled, setText) {
  const { selectableModels } = useAvailableModels()
  const listId = useId()
  const range = ref(null)
  const index = ref(0)
  const choices = computed(() => {
    if (!range.value || !enabled()) return []
    const term = range.value.query.toLowerCase()
    return selectableModels.value.filter(m => m.slug !== 'auto' && m.supports_tools !== false
      && [m.name, m.slug, m.provider_name].some(v => v?.toLowerCase().includes(term)))
  })
  function close() {
    range.value = null
  }
  function update() {
    const el = textarea.value
    if (!enabled() || !el || el.selectionStart !== el.selectionEnd) return close()
    const end = el.selectionStart
    const match = el.value.slice(0, end).match(/(?:^|\s)@([\w.-]*)$/u)
    if (!match || (end < el.value.length && !/\s/.test(el.value[end]))) return close()
    index.value = 0
    range.value = { query: match[1], start: end - match[1].length - 1, end }
  }
  function choose(model) {
    const el = textarea.value
    if (!el || !range.value || !model) return
    const { start, end } = range.value
    const prefix = el.value.slice(0, start) + `@model:${model.slug} `
    setText(prefix + el.value.slice(end).replace(/^ /, ''))
    close()
    nextTick(() => {
      el.focus()
      el.setSelectionRange(prefix.length, prefix.length)
    })
  }
  function keydown(event) {
    const count = choices.value.length
    if (!count || event.isComposing || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return false
    switch (event.key) {
      case 'ArrowDown':
      case 'ArrowUp':
        index.value = (index.value + (event.key === 'ArrowDown' ? 1 : -1) + count) % count
        nextTick(() => document.getElementById(`${listId}-${index.value}`)?.scrollIntoView({ block: 'nearest' }))
        break
      case 'Enter':
      case 'Tab':
        choose(choices.value[index.value])
        break
      case 'Escape':
        close()
        break
      default:
        return false
    }
    event.preventDefault()
    event.stopPropagation()
    return true
  }
  // A first keystroke can beat the chat's settings on a cold load.
  watch(enabled, active => {
    if (active && document.activeElement === textarea.value) update()
    else close()
  }, { flush: 'post' })
  watch(choices, rows => { if (index.value >= rows.length) index.value = 0 })
  return { listId, index, choices, close, update, choose, keydown }
}
