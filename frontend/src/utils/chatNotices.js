// The line a chat shows for a message Stimma wrote to the agent about work that
// ended outside its turn, or null for any other message. The message's own text
// is for the agent and is never shown.
export function backgroundNoticeText(metadata) {
  // Judged by the key alone: earlier versions saved some of these with a null
  // task, or with only the job.
  if (!metadata || !('background_task' in metadata || 'runtime_job' in metadata)) return null
  const task = metadata.background_task || { state: 'runtime_job' in metadata ? 'completed' : 'interrupted' }
  const label = task.label && task.label !== 'Running code' ? `: ${task.label}` : ''
  switch (task.state) {
    case 'interrupted':
      if (task.resumed) return 'Stimma restarted. Picking up where it left off'
      if (task.id) return `Background work was interrupted by a restart${label}`
      if (task.generations === 1) return 'A generation was interrupted by a restart'
      if (task.generations > 1) return `${task.generations} generations were interrupted by a restart`
      return 'Work was interrupted by a restart'
    case 'stopped': return `Background work was stopped${label}`
    case 'failed': return `Background work ended with an error${label}`
    default: return `Background work finished${label}`
  }
}
