import { getLoginUrl } from '../api'

const ERROR_MESSAGES = {
  forbidden: 'Your account does not have permission to access Narratible. Contact your administrator to be added to the authorized group.',
  invalid_state: 'The sign-in session expired or was interrupted. Please try signing in again.',
  provider_error: 'The identity provider returned an error during sign-in. Please try again.',
  auth_failed: 'Sign-in could not be completed. Please try again.',
  session_expired: 'Your session has expired. Please sign in again.',
}

export default function LoginScreen({ providerName = 'SSO', error = null, appVersion = 'dev' }) {
  const errorText = error ? ERROR_MESSAGES[error] || ERROR_MESSAGES.auth_failed : null
  const next = window.location.pathname + window.location.search

  return (
    <div className="auth-screen">
      <div className="auth-card">
        <img src="/logo.png" alt="narratible" className="auth-logo" />
        <div className="auth-subtitle">PDF → Audiobook</div>

        {errorText && (
          <div className="auth-error" role="alert">
            {errorText}
          </div>
        )}

        <p className="auth-description">
          Narratible is protected by single sign-on. Sign in to continue to your workspace.
        </p>

        <a className="btn btn-primary auth-signin-button" href={getLoginUrl(next)}>
          Sign in with {providerName}
        </a>

        <div className="auth-version" title={`narratible ${appVersion}`}>v{appVersion}</div>
      </div>
    </div>
  )
}