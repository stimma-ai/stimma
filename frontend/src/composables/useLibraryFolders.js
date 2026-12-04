/**
 * Image folders Stimma watches. A folder is added by its path on the
 * backend's machine (the picker browses there); Stimma scans it in the
 * background, so nothing waits for the scan.
 */
import { pickDirectory } from './useDirectoryPicker'
import { useSettingsApi } from './useSettingsApi'

/** The saved shape of a newly added folder. */
export function newFolderEntry(path) {
  return { path, refresh_interval_seconds: 300, markers: [] }
}

/** Ask for a folder: the system's picker when the backend is this machine, the in-app one otherwise. */
export function chooseFolder() {
  return pickDirectory({ title: 'Add folder' })
}

/** Add one folder to the current profile. A folder already there is left as it is. */
export async function addLibraryFolder(path) {
  const { fetchSettings, updateFolders } = useSettingsApi()
  const settings = await fetchSettings()
  const folders = settings?.folders || []
  if (folders.some(folder => folder.path === path)) return folders
  const next = [...folders, newFolderEntry(path)]
  await updateFolders(next)
  return next
}
