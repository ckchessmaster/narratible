import { useState, useCallback, useEffect, useRef } from 'react'
import { Terminal } from 'lucide-react'
import { AUTH_UNAUTHORIZED_EVENT, cancelTask, deleteProject, getAppInfo, getAuthStatus, getRuntimeEngines, getRuntimePreflight, getSystemInfo, getSettings, listProjects, logoutAuth } from './api'
import './App.css'
import './index.css'
import Step1Upload from './components/Step1Upload'
import Step2Editor from './components/Step2Editor'
import Step3TTS from './components/VoiceCatalogStep'
import Step4Export from './components/Step4Export'
import SettingsModal from './components/SettingsModal'
import DiagnosticsModal from './components/DiagnosticsModal'
import VoiceLibraryPage from './components/VoiceLibraryPage'
import LoginScreen from './components/LoginScreen'
import UpdateBanner from './components/UpdateBanner'
import Coachmark from './components/Coachmark'
import useTips from './useTips'
import useVersionCheck from './useVersionCheck'

const STEPS = [
  { label: 'Upload' },
  { label: 'Chapter Studio' },
  { label: 'Voice' },
  { label: 'Export' },
]

const STEP_BY_STATUS = {
  upload: 1,
  edit: 2,
  voice: 3,
  export: 4,
}

export default function App() {
  const {
    updateAvailable,
    updateInfo,
    reload: reloadUpdate,
    dismiss: dismissUpdate,
  } = useVersionCheck()
  // OIDC auth state — only active for Helm deployments with auth.enabled=true.
  // Local/dev/EXE builds get { enabled: false } and are completely unaffected.
  const [authState, setAuthState] = useState({ loading: true, enabled: false, authenticated: false, providerName: 'SSO', user: null })
  // Capture a fixed ?auth_error= code from the OIDC callback on first render,
  // then strip it from the URL so a refresh does not re-show the message.
  const [authError, setAuthError] = useState(() => {
    const url = new URL(window.location.href)
    const errorCode = url.searchParams.get('auth_error')
    if (errorCode) {
      url.searchParams.delete('auth_error')
      window.history.replaceState({}, '', `${url.pathname}${url.search}${url.hash}`)
      return errorCode
    }
    return null
  })
  const authEnabledRef = useRef(false)
  const [step, setStep] = useState(1)
  const [maxStep, setMaxStep] = useState(1)
  const [projectId, setProjectId] = useState(null)
  const [showSettings, setShowSettings] = useState(false)
  const [showDiagnostics, setShowDiagnostics] = useState(false)
  const [desktopAvailable, setDesktopAvailable] = useState(false)
  const [view, setView] = useState('wizard')
  const [voiceLibraryRevision, setVoiceLibraryRevision] = useState(0)
  const [toasts, setToasts] = useState([])
  const [cudaEnabled, setCudaEnabled] = useState(true)
  const [localLlmAvailable, setLocalLlmAvailable] = useState(false)
  const [runtimeProfiles, setRuntimeProfiles] = useState({})
  const [hasCloudKey, setHasCloudKey] = useState(false)
  const [hasModernizationLlm, setHasModernizationLlm] = useState(false)
  const [debugMode, setDebugMode] = useState(false)
  const [appVersion, setAppVersion] = useState(import.meta.env.VITE_APP_VERSION || 'dev')
  const [projects, setProjects] = useState([])
  const [projectsLoading, setProjectsLoading] = useState(false)
  const [deletingProjectId, setDeletingProjectId] = useState(null)
  const [projectSearch, setProjectSearch] = useState('')
  const { getActiveTips, dismiss, disableAll } = useTips()
  const wizardTips = getActiveTips(t => t.context === 'wizard' && t.step === step)
  const voiceLibraryTips = getActiveTips(t => t.context === 'voice-library')
  const activeTips = view === 'voice-library' ? voiceLibraryTips : wizardTips

  const refreshHardwareState = useCallback(() => {
    Promise.all([getSystemInfo(), getSettings(), getRuntimeEngines(), getRuntimePreflight()]).then(([info, cfg, runtime, preflight]) => {
      const gpus = info?.gpus ?? []
      const selectedIdx = cfg?.selected_gpu_index ?? 0
      const selectedGpu = gpus.find(g => g.index === selectedIdx) ?? gpus[0]
      const cloudConfigured = !!(cfg?.gemini_api_key || cfg?.openai_api_key)
      const profiles = Object.fromEntries((runtime?.profiles ?? []).map(profile => [profile.id, profile]))
      const hardwareReady = preflight?.supported ?? selectedGpu?.cuda ?? false
      const localLlmReady = hardwareReady && (!!runtime?.embedded_llm_available || profiles['embedded-llm']?.status === 'verified')
      const localConfigured = cfg?.llm_provider === 'local' && !!cfg?.embedded_llm_model && localLlmReady
      setCudaEnabled(hardwareReady)
      setLocalLlmAvailable(localLlmReady)
      setRuntimeProfiles(profiles)
      setHasCloudKey(cloudConfigured)
      setHasModernizationLlm(cloudConfigured || localConfigured)
      setDebugMode(!!(cfg?.debug_mode))
    }).catch(() => {})
  }, [])

  // Determine auth state on mount; protected data loads are gated on it so no
  // request fires (and no 401 flash appears) before we know whether a session
  // exists. When auth is disabled (local/EXE) this resolves immediately.
  useEffect(() => {
    let cancelled = false
    getAuthStatus()
      .then(status => {
        if (cancelled) return
        setAuthState({
          loading: false,
          enabled: !!status?.enabled,
          authenticated: !!status?.authenticated,
          providerName: status?.provider_name || 'SSO',
          user: status?.user || null,
        })
      })
      .catch(() => {
        // Status endpoint unreachable — assume unauthenticated local mode so the
        // app still renders (a subsequent 401 will surface the login screen).
        if (!cancelled) setAuthState(s => ({ ...s, loading: false }))
      })
    return () => { cancelled = true }
  }, [])

  useEffect(() => { authEnabledRef.current = authState.enabled }, [authState.enabled])

  const authReady = !authState.loading && (!authState.enabled || authState.authenticated)

  // If a protected request is rejected mid-session, return to the login screen.
  useEffect(() => {
    const handler = () => {
      if (!authEnabledRef.current) return
      setShowSettings(false)
      setShowDiagnostics(false)
      setAuthError('session_expired')
      setAuthState(prev => ({ ...prev, authenticated: false, user: null }))
    }
    window.addEventListener(AUTH_UNAUTHORIZED_EVENT, handler)
    return () => window.removeEventListener(AUTH_UNAUTHORIZED_EVENT, handler)
  }, [])

  const handleSignOut = useCallback(async () => {
    try {
      const res = await logoutAuth()
      if (res?.logout_url) {
        window.location.href = res.logout_url
        return
      }
    } catch {
      // Fall through to local sign-out below.
    }
    setAuthError(null)
    setAuthState(prev => ({ ...prev, authenticated: false, user: null }))
  }, [])

  // Fetch on mount (gated on auth state)
  useEffect(() => { if (authReady) refreshHardwareState() }, [authReady, refreshHardwareState])
  useEffect(() => {
    getAppInfo()
      .then(appInfo => {
        setAppVersion(appInfo?.version || import.meta.env.VITE_APP_VERSION || 'dev')
        const desktopIsAvailable = !!appInfo?.desktop?.available
        setDesktopAvailable(desktopIsAvailable)
        const url = new URL(window.location.href)
        if (desktopIsAvailable && url.searchParams.get('diagnostics') === '1') {
          setShowDiagnostics(true)
          url.searchParams.delete('diagnostics')
          window.history.replaceState({}, '', `${url.pathname}${url.search}${url.hash}`)
        }
      })
      .catch(() => {})
  }, [])

  const refreshProjects = useCallback(() => {
    setProjectsLoading(true)
    listProjects()
      .then(items => setProjects((items ?? []).slice().sort((a, b) => (b.updated_at || '').localeCompare(a.updated_at || ''))))
      .catch(() => {})
      .finally(() => setProjectsLoading(false))
  }, [])

  useEffect(() => {
    if (!authReady) return
    const timer = setTimeout(refreshProjects, 0)
    return () => clearTimeout(timer)
  }, [authReady, refreshProjects])

  const toast = useCallback((message, type = 'info') => {
    const id = Date.now()
    setToasts(t => [...t, { id, message, type }])
    setTimeout(() => setToasts(t => t.filter(x => x.id !== id)), 4000)
  }, [])

  const nextCallRef = useRef(0)
  const next = () => {
    const now = Date.now()
    if (now - nextCallRef.current < 450) return
    nextCallRef.current = now
    setStep(s => { const n = Math.min(s + 1, 4); setMaxStep(m => Math.max(m, n)); return n })
  }
  const back = () => setStep(s => Math.max(s - 1, 1))
  const resumeProject = (project) => {
    const resumeStep = STEP_BY_STATUS[project.current_step] || (project.chapter_count ? 2 : 1)
    setProjectId(project.id)
    setStep(resumeStep)
    setMaxStep(Math.max(resumeStep, project.chapter_count ? 2 : 1))
    setView('wizard')
  }

  const handleDeleteProject = async (project) => {
    if (!window.confirm(`Delete project "${project.title}"? This cannot be undone.`)) return
    setDeletingProjectId(project.id)
    try {
      await deleteProject(project.id)
      toast(`Deleted project: ${project.title}`, 'success')
      refreshProjects()
    } catch (e) {
      toast(e.message || 'Failed to delete project.', 'error')
    } finally {
      setDeletingProjectId(null)
    }
  }

  const normalizedProjectSearch = projectSearch.trim().toLowerCase()
  const filteredProjects = normalizedProjectSearch
    ? projects.filter(project => {
        const title = (project.title || '').toLowerCase()
        const author = (project.author || '').toLowerCase()
        return title.includes(normalizedProjectSearch) || author.includes(normalizedProjectSearch)
      })
    : projects

  // While the auth state resolves, show a minimal shell (no workspace flash).
  if (authState.loading) {
    return (
      <div className="auth-boot-shell" aria-busy="true">
        <img src="/logo.png" alt="narratible" style={{ height: 40, width: 'auto' }} />
        <div className="text-sm text-muted">Loading…</div>
      </div>
    )
  }

  // OIDC enabled but not signed in: show only the login screen.
  if (authState.enabled && !authState.authenticated) {
    return (
      <>
        <LoginScreen
          providerName={authState.providerName}
          error={authError}
          appVersion={appVersion}
        />
        <div className="toast-container">
          <UpdateBanner
            updateAvailable={updateAvailable}
            version={updateInfo?.version}
            onReload={reloadUpdate}
            onDismiss={dismissUpdate}
          />
        </div>
      </>
    )
  }

  return (
    <div className="app">
      {/* Header */}
      <header className="header">
        <div className="header-brand">
          <img src="/logo.png" alt="narratible" style={{ height: 36, width: 'auto' }} />
          <span className="header-subtitle">PDF → Audiobook</span>
        </div>

        <nav className="stepper">
          {STEPS.map((s, i) => {
            const n = i + 1
            const isActive = view === 'wizard' && step === n
            const isDone = view === 'wizard' && step > n
            const isReachable = n <= maxStep && (view !== 'wizard' || n !== step)
            return (
              <div
                key={n}
                className="step-item"
                style={{ cursor: isReachable ? 'pointer' : 'default' }}
                onClick={() => { if (isReachable) { setView('wizard'); setStep(n) } }}
              >
                {i > 0 && <div className="step-connector" />}
                <div className={`step-num ${isActive ? 'active' : isDone ? 'done' : ''}`}>
                  {isDone ? '✓' : n}
                </div>
                <span className={`step-label ${isActive ? 'active' : ''}`}>{s.label}</span>
              </div>
            )
          })}
        </nav>

        <div className="header-actions">
          <span className="app-version" title={`narratible ${appVersion}`}>v{appVersion}</span>
          {authState.enabled && authState.authenticated && (
            <>
              <span
                className="header-user-badge"
                title={authState.user?.email || authState.user?.preferred_username || authState.user?.sub || 'Signed in'}
              >
                {authState.user?.name || authState.user?.email || authState.user?.preferred_username || 'Signed in'}
              </span>
              <button className="btn btn-ghost btn-sm" onClick={handleSignOut}>
                Sign out
              </button>
            </>
          )}
          {desktopAvailable && (
            <button
              className="btn btn-ghost btn-sm"
              data-tip-anchor="diagnostics-button"
              onClick={() => setShowDiagnostics(true)}
            >
              <Terminal size={15} aria-hidden="true" /> Diagnostics
            </button>
          )}
          <button
            className={`btn btn-ghost btn-sm${view === 'voice-library' ? ' is-active' : ''}`}
            data-tip-anchor="voice-library-button"
            onClick={() => setView('voice-library')}
          >
            Manage Voices
          </button>
          {(step > 1 || projectId) && (
            <button className="btn btn-ghost btn-sm" onClick={() => { if (projectId) cancelTask(projectId).catch(() => {}); setProjectId(null); setStep(1); setMaxStep(1); setView('wizard') }}>
              ↺ Clear Project
            </button>
          )}
          <button className="btn btn-ghost btn-sm" data-tip-anchor="settings-button" onClick={() => setShowSettings(true)}>
            ⚙ Settings
          </button>
        </div>
      </header>

      {/* Main */}
      <main className="main">
        {view === 'voice-library' ? (
          <VoiceLibraryPage
            onBack={() => setView('wizard')}
            toast={toast}
            onChanged={() => setVoiceLibraryRevision(value => value + 1)}
            runtimeProfiles={runtimeProfiles}
          />
        ) : (
          <>
            {!projectId && step === 1 && (
              <section className="resume-panel" data-tip-anchor="resume-projects">
                <div>
                  <div className="step-title">Start or resume</div>
                  <div className="step-desc">Pick up an existing project without re-running completed parsing, cleanup, or TTS work.</div>
                </div>
                {projects.length > 0 && (
                  <div className="resume-search-row" data-tip-anchor="resume-search">
                    <input
                      type="text"
                      className="resume-search-input"
                      value={projectSearch}
                      onChange={e => setProjectSearch(e.target.value)}
                      placeholder="Search projects by title or author"
                      aria-label="Search projects"
                    />
                    {projectSearch && (
                      <button type="button" className="btn btn-ghost btn-sm" onClick={() => setProjectSearch('')}>
                        Clear
                      </button>
                    )}
                    <span className="resume-search-count">
                      {filteredProjects.length} of {projects.length}
                    </span>
                  </div>
                )}
                {projectsLoading ? (
                  <div className="text-sm text-muted">Loading projects…</div>
                ) : filteredProjects.length ? (
                  <div className="resume-list-scroll">
                    <div className="resume-grid">
                      {filteredProjects.map(project => (
                        <article key={project.id} className="resume-card glass-hover">
                          <button type="button" className="resume-open" onClick={() => resumeProject(project)}>
                            <span className="resume-title">{project.title}</span>
                            <span className="resume-meta">
                              {project.author || 'Unknown author'} · {project.chapter_count || 0} chapter{project.chapter_count === 1 ? '' : 's'} · {project.current_step || 'upload'}
                            </span>
                          </button>
                          <button
                            type="button"
                            className="btn btn-danger btn-sm resume-delete"
                            data-tip-anchor="resume-delete"
                            disabled={deletingProjectId === project.id}
                            onClick={() => handleDeleteProject(project)}
                          >
                            {deletingProjectId === project.id ? 'Deleting…' : 'Delete'}
                          </button>
                        </article>
                      ))}
                    </div>
                  </div>
                ) : projects.length ? (
                  <div className="text-sm text-muted">No projects match that search.</div>
                ) : (
                  <div className="text-sm text-muted">No saved projects yet. Create one below.</div>
                )}
              </section>
            )}
            <div style={{ display: step === 1 ? 'block' : 'none' }}>
              <Step1Upload
                projectId={projectId}
                setProjectId={setProjectId}
                isActive={step === 1}
                onNext={next}
                toast={toast}
                cudaEnabled={cudaEnabled}
                hasCloudKey={hasCloudKey}
                hasModernizationLlm={hasModernizationLlm}
                debugMode={debugMode}
                onProjectChanged={refreshProjects}
              />
            </div>
            <div style={{ display: step === 2 ? 'block' : 'none' }}>
              <Step2Editor
                projectId={projectId}
                isActive={step === 2}
                onNext={next}
                onBack={back}
                toast={toast}
                debugMode={debugMode}
                cudaEnabled={cudaEnabled}
                hasCloudKey={hasCloudKey}
                localLlmAvailable={localLlmAvailable}
              />
            </div>
            <div style={{ display: step === 3 ? 'block' : 'none' }}>
              <Step3TTS
                projectId={projectId}
                isActive={step === 3}
                onNext={next}
                onBack={back}
                toast={toast}
                cudaEnabled={cudaEnabled}
                runtimeProfiles={runtimeProfiles}
                onOpenVoiceLibrary={() => setView('voice-library')}
                voiceLibraryRevision={voiceLibraryRevision}
              />
            </div>
            <div style={{ display: step === 4 ? 'block' : 'none' }}>
              <Step4Export
                projectId={projectId}
                isActive={step === 4}
                onBack={back}
                toast={toast}
              />
            </div>
          </>
        )}
      </main>

      {/* First-time-user coach-mark tips (hidden while Settings modal is open) */}
      {!showSettings && !showDiagnostics && (
        <Coachmark tips={activeTips} onDismiss={dismiss} onDisableAll={disableAll} zIndex={250} />
      )}

      {/* Settings modal */}
      {showSettings && (
        <SettingsModal onClose={() => { setShowSettings(false); refreshHardwareState() }} toast={toast} />
      )}

      {showDiagnostics && (
        <DiagnosticsModal onClose={() => setShowDiagnostics(false)} toast={toast} />
      )}

      {/* Toasts */}
      <div className="toast-container">
        <UpdateBanner
          updateAvailable={updateAvailable}
          version={updateInfo?.version}
          onReload={reloadUpdate}
          onDismiss={dismissUpdate}
        />
        {toasts.map(t => (
          <div key={t.id} className={`toast toast-${t.type}`}>{t.message}</div>
        ))}
      </div>
    </div>
  )
}
