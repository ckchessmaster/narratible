import { useCallback, useEffect, useRef, useState } from 'react'

const CURRENT_BUILD_ID = import.meta.env.VITE_BUILD_ID || ''

/**
 * Polls `/version.json` to detect when a newer build has been deployed and
 * prompts the user to reload without losing control over dismissal per build.
 */
export default function useVersionCheck({
  pollIntervalMs = 60_000,
  focusThrottleMs = 5_000,
} = {}) {
  const [availableUpdate, setAvailableUpdate] = useState(null)
  const [dismissedBuildId, setDismissedBuildId] = useState(null)
  const inFlightRef = useRef(false)
  const lastCheckAtRef = useRef(0)

  const checkForUpdate = useCallback(async () => {
    if (!CURRENT_BUILD_ID || inFlightRef.current) return false
    inFlightRef.current = true
    lastCheckAtRef.current = Date.now()
    try {
      const res = await fetch(`/version.json?t=${Date.now()}`, {
        cache: 'no-store',
      })
      if (!res.ok) return false
      const data = await res.json()
      if (data?.buildId && data.buildId !== CURRENT_BUILD_ID) {
        setAvailableUpdate({
          buildId: String(data.buildId),
          version: typeof data.version === 'string' ? data.version : null,
        })
        return true
      }
      return false
    } catch {
      // Ignore transient network/JSON errors during rolling restarts.
      return false
    } finally {
      inFlightRef.current = false
    }
  }, [])

  useEffect(() => {
    if (!CURRENT_BUILD_ID) return undefined

    const intervalId = window.setInterval(() => {
      if (document.visibilityState === 'visible') {
        checkForUpdate()
      }
    }, pollIntervalMs)

    const maybeCheckOnResume = () => {
      if (document.visibilityState !== 'visible') return
      if (Date.now() - lastCheckAtRef.current < focusThrottleMs) return
      checkForUpdate()
    }

    const handlePreloadError = async () => {
      const detected = await checkForUpdate()
      if (!detected) {
        setAvailableUpdate((prev) => prev || { buildId: 'preload-error', version: null })
      }
    }

    document.addEventListener('visibilitychange', maybeCheckOnResume)
    window.addEventListener('focus', maybeCheckOnResume)
    window.addEventListener('vite:preloadError', handlePreloadError)

    return () => {
      window.clearInterval(intervalId)
      document.removeEventListener('visibilitychange', maybeCheckOnResume)
      window.removeEventListener('focus', maybeCheckOnResume)
      window.removeEventListener('vite:preloadError', handlePreloadError)
    }
  }, [checkForUpdate, focusThrottleMs, pollIntervalMs])

  const reload = useCallback(() => {
    window.location.reload()
  }, [])

  const dismiss = useCallback(() => {
    setDismissedBuildId(availableUpdate?.buildId ?? null)
  }, [availableUpdate])

  const updateAvailable = Boolean(
    availableUpdate && availableUpdate.buildId !== dismissedBuildId,
  )

  return {
    updateAvailable,
    updateInfo: availableUpdate,
    reload,
    dismiss,
  }
}
