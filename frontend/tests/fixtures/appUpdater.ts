import { initApiConfig } from '../../src/apiConfig'
import { markUpdaterOwner, useAppUpdater } from '../../src/composables/useAppUpdater'

const updater = useAppUpdater()

Object.assign(window, {
  appUpdater: {
    async start() {
      await initApiConfig()
      markUpdaterOwner()
    },
    load: updater.loadPreferences,
    check: updater.checkForUpdates,
    snapshot: () => ({
      policy: updater.policy.value,
      available: updater.availableVersion.value,
      staged: updater.stagedVersion.value,
      lastCheckedAt: updater.lastCheckedAt.value,
    }),
  },
})
