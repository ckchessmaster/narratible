import { RefreshCw, X } from 'lucide-react'

/**
 * Compact bottom-right reload prompt rendered inside `.toast-container` when
 * a newer frontend build is live on the server.
 */
export default function UpdateBanner({ updateAvailable, version, onReload, onDismiss }) {
  if (!updateAvailable) return null

  const normalizedVersion = version && version !== 'dev' ? version.replace(/^v/, '') : ''
  const subtitle = normalizedVersion
    ? `Reload to apply narratible v${normalizedVersion}`
    : 'Reload to apply the latest narratible'

  return (
    <div className="update-banner" role="status" aria-live="polite">
      <div className="update-banner-text">
        <div className="update-banner-title">New version available</div>
        <div className="update-banner-desc">{subtitle}</div>
      </div>
      <div className="update-banner-actions">
        <button type="button" className="btn btn-primary btn-sm" onClick={onReload}>
          <RefreshCw size={14} />
          Reload
        </button>
        <button
          type="button"
          className="update-banner-dismiss"
          onClick={onDismiss}
          aria-label="Dismiss update notification"
          title="Dismiss"
        >
          <X size={15} />
        </button>
      </div>
    </div>
  )
}
