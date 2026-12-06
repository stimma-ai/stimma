/**
 * App singleton wiring `createMediaCacheCoordinator` to Electron IPC,
 * browser Cache Storage, WebSocket deletion events, and remote dragCache.
 */

import { getApiBase, isDesktop as checkIsDesktop } from '../apiConfig'
import { desktop } from '../desktop'
import { getCachedPin } from './usePinLock'
import { getCurrentDbGuid, getCurrentProfileId } from './useProfile'
import { clearRemoteDragCache } from './useDesktopDrag'
import {
  createMediaCacheCoordinator,
  defaultCacheStorage,
  defaultStorage,
} from '../utils/mediaCache'
import { clearDecodedImageCache, evictDecodedImageHashes } from '../utils/decodedImageCache'

export const mediaCacheCoordinator = createMediaCacheCoordinator({
  isDesktop: () => checkIsDesktop(),
  getApiBase: () => getApiBase(),
  getCurrentDbGuid: () => getCurrentDbGuid(),
  getCurrentProfileId: () => getCurrentProfileId(),
  getCachedPin: (profileId) => (profileId ? getCachedPin(profileId) : null),
  listDesktopHashes: (dbGuid) => desktop.listMediaCacheHashes(dbGuid),
  evictDesktopHashes: (dbGuid, hashes) => desktop.evictMediaCacheHashes(dbGuid, hashes),
  invalidateDesktopWrites: (dbGuid) => desktop.invalidateMediaCacheWrites(dbGuid),
  clearDesktopCache: (dbGuid) => desktop.clearMediaCache(dbGuid),
  syncDesktopProfileStates: (states) => desktop.syncMediaCacheProfileStates(states),
  clearDesktopDragCache: (mediaIds) => clearRemoteDragCache(mediaIds),
  evictMemoryHashes: (hashes) => evictDecodedImageHashes(hashes),
  clearMemoryCache: () => clearDecodedImageCache(),
  storage: () => defaultStorage(),
  cacheStorage: () => defaultCacheStorage(),
  fetchImpl: (...args) => fetch(...args),
})

/**
 * Register the surgical media-cache Service Worker for web/mobile browser
 * clients. Skipped in Electron (which caches at the local proxy layer) and
 * outside secure contexts.
 */
export function registerMediaCacheServiceWorker() {
  if (checkIsDesktop()) return
  if (typeof window === 'undefined' || !window.isSecureContext) return
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) return
  void navigator.serviceWorker.register('/media-cache-sw.js', { scope: '/' }).catch(() => {})
}
