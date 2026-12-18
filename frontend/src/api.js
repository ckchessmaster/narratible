const BASE = '/api'
const parsedPollIntervalMs = Number.parseInt(import.meta.env?.VITE_TASK_POLL_INTERVAL_MS ?? '2000', 10)
const DEFAULT_TASK_POLL_INTERVAL_MS = Number.isFinite(parsedPollIntervalMs) && parsedPollIntervalMs > 0
  ? parsedPollIntervalMs
  : 2000

// Fired when the backend rejects a request because the OIDC session is missing
// or expired (Helm deployments with auth.enabled=true). App.jsx listens for it
// and returns to the sign-in screen.
export const AUTH_UNAUTHORIZED_EVENT = 'narratible:unauthorized'

function notifyUnauthorized() {
  window.dispatchEvent(new Event(AUTH_UNAUTHORIZED_EVENT))
}

function handleUnauthorized(res, path) {
  // The auth status endpoint itself must never trigger the login screen.
  if (res.status === 401 && path !== '/auth/status') {
    notifyUnauthorized()
  }
}

// Turns an HTTP error response body into a short human-readable message.
// Proxies (Cloudflare 520/524, nginx 502/504) return full HTML error pages,
// which must never be dumped verbatim into UI toasts.
export function formatHttpErrorMessage(status, statusText, text = '') {
  const raw = (text || '').trim()
  const httpFallback = () => {
    const parts = []
    if (status) parts.push(`HTTP ${status}`)
    if (statusText) parts.push(statusText)
    return parts.length ? parts.join(': ') : 'The request failed.'
  }
  if (!raw) return httpFallback()
  try {
    const parsed = JSON.parse(raw)
    const detail = parsed && (parsed.detail ?? parsed.message)
    if (typeof detail === 'string' && detail.trim()) return detail.trim()
  } catch {
    // Not JSON — fall through to HTML/plain-text handling below
  }
  if (/<html[\s>]/i.test(raw) || /<\/(?:html|body|div)>/i.test(raw)) {
    const titleMatch = raw.match(/<title[^>]*>([\s\S]*?)<\/title>/i)
    const title = titleMatch
      ? titleMatch[1].replace(/<[^>]+>/g, '').replace(/\s+/g, ' ').trim()
      : ''
    // Cloudflare/nginx titles often look like "example.com | 520: Web server is returning an unknown error".
    const titled = title.match(/(?:^|\|)\s*(\d{3}):\s*(.+)$/)
    if (titled) return `HTTP ${titled[1]}: ${titled[2]}`
    if (title) return status ? `HTTP ${status}: ${title}` : title
    return status
      ? `HTTP ${status}: The server returned an unexpected error page (likely a temporary proxy or gateway issue). Please try again.`
      : 'The server returned an unexpected error page. Please try again.'
  }
  if (raw.length > 300) return `${raw.slice(0, 300).trim()}…`
  return raw
}

async function request(method, path, body, isFormData = false, signal = undefined) {
  const opts = { method, headers: {}, signal }
  if (body) {
    if (isFormData) {
      opts.body = body
    } else {
      opts.headers['Content-Type'] = 'application/json'
      opts.body = JSON.stringify(body)
    }
  }
  const res = await fetch(`${BASE}${path}`, opts)
  handleUnauthorized(res, path)
  if (!res.ok) {
    const text = await res.text()
    throw new Error(formatHttpErrorMessage(res.status, res.statusText, text))
  }
  if (res.status === 204) return null
  return res.json()
}

// API endpoints
export const getAppInfo = () => request('GET', '/health')

// Auth (only active in Helm deployments with OIDC enabled; no-ops otherwise)
export const getAuthStatus = () => request('GET', '/auth/status')
export const logoutAuth = () => request('POST', '/auth/logout')
export const getLoginUrl = (next) =>
  `${BASE}/auth/login?next=${encodeURIComponent(next || window.location.pathname + window.location.search)}`

function desktopLogQuery(options = {}) {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(options)) {
    if (value !== undefined && value !== null && value !== '') params.set(key, value)
  }
  const query = params.toString()
  return query ? `?${query}` : ''
}

export const getDesktopLogs = ({ lines = 200, level, contains, signal } = {}) =>
  request('GET', `/desktop/logs${desktopLogQuery({ lines, level, contains })}`, null, false, signal)
export const watchDesktopLogs = ({ startOffset, seconds = 10, maxLines = 200, level, contains, signal } = {}) =>
  request('GET', `/desktop/logs/watch${desktopLogQuery({ start_offset: startOffset, seconds, max_lines: maxLines, level, contains })}`, null, false, signal)
export const openDesktopLogFolder = () => request('POST', '/desktop/open-log-folder')
export const quitDesktopApp = () => request('POST', '/desktop/quit')

// Settings
export const getSettings = () => request('GET', '/settings')
export const saveSettings = (cfg) => request('PUT', '/settings', cfg)
export const getSystemInfo = () => request('GET', '/system/info')
export const getRuntimeEngines = () => request('GET', '/runtime/engines')
export const getRuntimePreflight = () => request('GET', '/runtime/preflight')
export const installRuntimeEngine = profile => request('POST', `/runtime/engines/${encodeURIComponent(profile)}/install`)
export const repairRuntimeEngine = profile => request('POST', `/runtime/engines/${encodeURIComponent(profile)}/repair`)
export const verifyRuntimeEngine = profile => request('POST', `/runtime/engines/${encodeURIComponent(profile)}/verify`)
export const removeRuntimeEngine = profile => request('DELETE', `/runtime/engines/${encodeURIComponent(profile)}`)

// Key validation
export const validateGeminiKey = (api_key) => request('POST', '/validate/gemini-key', { api_key })
export const getGeminiModels = (api_key) =>
  request('GET', `/gemini/models?api_key=${encodeURIComponent(api_key)}`)
export const validateOpenAIKey = (api_key) => request('POST', '/validate/openai-key', { api_key })
export const validateHuggingFaceToken = (api_key) => request('POST', '/validate/huggingface-token', { api_key })

// Projects
export const listProjects = () => request('GET', '/projects')
export const createProject = (title, author) => request('POST', '/projects', { title, author })
export const getProject = (id) => request('GET', `/projects/${id}`)
export const updateProject = (id, updates) => request('PATCH', `/projects/${id}`, updates)
export const deleteProject = (id) => request('DELETE', `/projects/${id}`)

// PDF
export const uploadPdf = (projectId, file) => {
  const fd = new FormData()
  fd.append('file', file)
  return request('POST', `/projects/${projectId}/upload-pdf`, fd, true)
}

export const parsePdf = (projectId, cleaner = 'regex', modules = [], cleaningProfile = 'safe', modernizationProfile = 'standard_modern') => {
  const moduleParams = modules.map(m => `&modules=${encodeURIComponent(m)}`).join('')
  return request('POST', `/projects/${projectId}/parse?cleaner=${cleaner}&cleaning_profile=${encodeURIComponent(cleaningProfile)}&modernization_profile=${encodeURIComponent(modernizationProfile)}${moduleParams}`)
}

export const getParsingModules = () => request('GET', '/parsing-modules')
export const getCleaningProfiles = () => request('GET', '/cleaning-profiles')
export const getModernizationProfiles = () => request('GET', '/modernization-profiles')

export const cancelTask = (projectId) => request('POST', `/projects/${projectId}/cancel`)

// PDF Pages & Inspection
export const getPageInfo = (projectId) => request('GET', `/projects/${projectId}/pages/info`)
export const pageImageUrl = (projectId, pageNumber, dpi = 150) =>
  `${BASE}/projects/${projectId}/pages/${pageNumber}.jpg?dpi=${dpi}`

// Semantic Layout & Zoning
export const getPageLayout = (projectId, pageNumber, recompute = false) =>
  request('GET', `/projects/${projectId}/pages/${pageNumber}/layout${recompute ? '?recompute=true' : ''}`)

export const updatePageLayout = (projectId, pageNumber, blocks, reextractText = true) =>
  request('POST', `/projects/${projectId}/pages/${pageNumber}/layout`, {
    blocks,
    reextract_text: reextractText,
  })

export const propagateLayout = (projectId, payload) =>
  request('POST', `/projects/${projectId}/layout/propagate`, payload)

export const reextractAllLayouts = (projectId) =>
  request('POST', `/projects/${projectId}/layout/reextract-all`)


// Chapters
export const getChapters = (id) => request('GET', `/projects/${id}/chapters`)
export const saveChapters = (id, chapters) => request('PUT', `/projects/${id}/chapters`, chapters)
export const updateChapter = (projectId, chapterId, updates) =>
  request('PATCH', `/projects/${projectId}/chapters/${encodeURIComponent(chapterId)}`, updates)
export const getDebugChapters = (id) => request('GET', `/projects/${id}/debug-chapters`)
export const getDebugPrompt = (id) => request('GET', `/projects/${id}/debug-prompt`)
export const getCleaningEval = (id) => request('GET', `/projects/${id}/cleaning-eval`)
export const saveCleaningEval = (id, evaluation) => request('PUT', `/projects/${id}/cleaning-eval`, evaluation)
export const redoCleaningChunk = (id, chapterIndex, chunkId, cleaningProfile = 'balanced', provider = null) =>
  request('POST', `/projects/${id}/chapters/${chapterIndex}/chunks/${chunkId}/redo-cleaning`, { cleaning_profile: cleaningProfile, provider })
export const applyCleaningVariant = (id, chapterIndex, chunkId, variantId, applyToChapterText = false) =>
  request('POST', `/projects/${id}/chapters/${chapterIndex}/chunks/${chunkId}/apply-variant`, { variant_id: variantId, apply_to_chapter_text: applyToChapterText })
export const batchRedoCleaning = (id, chunks, cleaningProfile = 'balanced', provider = null) =>
  request('POST', `/projects/${id}/batch-redo-cleaning`, { chunks, cleaning_profile: cleaningProfile, provider })
export const getCleaningReport = (id) => request('GET', `/projects/${id}/cleaning-report`)
export const expandScripture = (id, chapterIndex = null) =>
  request('POST', `/projects/${id}/expand-scripture`, { chapter_index: chapterIndex })
export const cleanTextOnDemand = async (
  id,
  chapterIndex = null,
  provider = 'regex',
  cleaningProfile = 'safe',
  modernize = false,
  modernizationProfile = 'standard_modern',
  onProgress = null
) => {
  const res = await request('POST', `/projects/${id}/clean-text`, {
    chapter_index: chapterIndex,
    provider,
    cleaning_profile: cleaningProfile,
    modernize,
    modernization_profile: modernizationProfile,
    background: true,
  })
  if (res?.task_id) {
    const task = await pollTask(res.task_id, (t) => {
      if (onProgress) {
        onProgress(t)
      }
    })
    return {
      message: task.message,
      chapters: task.chapters,
      modified_blocks_count: task.modified_blocks_count || 0,
    }
  }
  return res
}
export const enhanceText = (id, options = {}) =>
  request('POST', `/projects/${id}/enhance-text`, options)
export const reflowProse = (id, chapterIndex = null) =>
  request('POST', `/projects/${id}/reflow-prose`, { chapter_index: chapterIndex })
export const stitchParagraphs = (id, chapterIndex = null) =>
  request('POST', `/projects/${id}/stitch-paragraphs`, { chapter_index: chapterIndex })
export const resolveProposal = (id, action = 'accept', chapterIndex = null, blockId = null) =>
  request('POST', `/projects/${id}/resolve-proposal`, { action, chapter_index: chapterIndex, block_id: blockId })
export const getModernizationEval = (id) => request('GET', `/projects/${id}/modernization-eval`)
export const saveModernizationEval = (id, evaluation) => request('PUT', `/projects/${id}/modernization-eval`, evaluation)
export const modernizeChapter = (id, chapterIndex, modernizationProfile = 'standard_modern', provider = null) =>
  request('POST', `/projects/${id}/chapters/${chapterIndex}/modernize`, { modernization_profile: modernizationProfile, provider })
export const modernizeProject = (id, modernizationProfile = 'standard_modern', provider = null) =>
  request('POST', `/projects/${id}/modernize`, { modernization_profile: modernizationProfile, provider })
export const redoModernizationChunk = (id, chapterIndex, chunkId, modernizationProfile = 'standard_modern', provider = null, redoMode = 'try_again', instruction = null) =>
  request('POST', `/projects/${id}/chapters/${chapterIndex}/modernization-chunks/${chunkId}/redo`, { modernization_profile: modernizationProfile, provider, redo_mode: redoMode, instruction })
export const applyModernizationVariant = (id, chapterIndex, chunkId, variantId, applyToChapterText = false) =>
  request('POST', `/projects/${id}/chapters/${chapterIndex}/modernization-chunks/${chunkId}/apply-variant`, { variant_id: variantId, apply_to_chapter_text: applyToChapterText })
export const selectModernizationVariant = (id, chapterIndex, chunkId, variantId) =>
  request('POST', `/projects/${id}/chapters/${chapterIndex}/modernization-chunks/${chunkId}/select-variant`, { variant_id: variantId })
export const skipModernizationChunk = (id, chapterIndex, chunkId) =>
  request('POST', `/projects/${id}/chapters/${chapterIndex}/modernization-chunks/${chunkId}/skip`)
export const clearModernizationSelection = (id, chapterIndex, chunkId) =>
  request('POST', `/projects/${id}/chapters/${chapterIndex}/modernization-chunks/${chunkId}/clear-selection`)
export const commitModernizationSession = (id, chapterIndex) =>
  request('POST', `/projects/${id}/chapters/${chapterIndex}/modernization/commit`)
export const undoLastModernizationCommit = (id, chapterIndex) =>
  request('POST', `/projects/${id}/chapters/${chapterIndex}/modernization/undo-last-commit`)
export const discardModernizationSession = (id, chapterIndex) =>
  request('POST', `/projects/${id}/chapters/${chapterIndex}/modernization/discard`)

// Cover
export const uploadCover = (projectId, file) => {
  const fd = new FormData()
  fd.append('file', file)
  return request('POST', `/projects/${projectId}/upload-cover`, fd, true)
}

// TTS
export const getVoices = (engine = 'edge-tts') => request('GET', `/tts/voices?engine=${engine}`)

// Shared async_mode preview flow: POST the preview request (the backend
// replies 202 immediately instead of holding the connection open across a
// cold model download — Cloudflare cuts those off with 520/524), poll the
// task for progress, then fetch the finished audio. Resolves with the audio
// Response (has .ok / .blob()) so callers are unchanged.
async function fetchAsyncPreviewAudio(previewPromise, requestPath, onProgress) {
  // Await the POST fetch itself before inspecting the response — callers pass
  // the in-flight promise, and accessing .ok/.text() on it would throw.
  const postRes = await previewPromise
  handleUnauthorized(postRes, requestPath)
  if (!postRes.ok) {
    const text = await postRes.text()
    throw new Error(formatHttpErrorMessage(postRes.status, postRes.statusText, text))
  }
  const { task_id: taskId, audio_url: audioUrl } = await postRes.json()
  await pollTask(taskId, (task) => {
    if (onProgress && task) onProgress(task)
  }, 350)
  const audioRes = await fetch(audioUrl)
  handleUnauthorized(audioRes, audioUrl)
  if (!audioRes.ok) {
    const text = await audioRes.text()
    throw new Error(formatHttpErrorMessage(audioRes.status, audioRes.statusText, text))
  }
  return audioRes
}

export const ttsPreview = (projectId, text, engine, voice, speed, chatterbox = {}, enabledModules = null, onProgress = null) => {
  if (onProgress) onProgress({ progress: 5, message: `Synthesizing with ${engine}…` })
  return fetchAsyncPreviewAudio(
    fetch(`${BASE}/projects/${projectId}/tts/preview`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        engine,
        voice,
        speed,
        ...chatterbox,
        ...(enabledModules ? { enabled_modules: enabledModules } : {}),
        async_mode: true,
      }),
    }),
    `/projects/${projectId}/tts/preview`,
    onProgress,
  )
}
export const ttsDebugText = (projectId, text, engine, voice, speed, enabledModules = null) =>
  request('POST', `/projects/${projectId}/tts/debug-text`, {
    text,
    engine,
    voice,
    speed,
    ...(enabledModules ? { enabled_modules: enabledModules } : {}),
  })
export const synthesizeBook = (projectId, engine, voice, speed, singleFile = false, audioFormat = 'm4b', readHeadings = true, force = false) =>
  request('POST', `/projects/${projectId}/tts/synthesize?engine=${encodeURIComponent(engine)}&voice=${encodeURIComponent(voice)}&speed=${speed}&single_file=${singleFile}&audio_format=${encodeURIComponent(audioFormat)}&read_headings=${readHeadings}&force=${force}`)
export const synthesizeChapter = (projectId, chapterId, force = false) =>
  request('POST', `/projects/${projectId}/chapters/${encodeURIComponent(chapterId)}/tts?force=${force}`)
export const chapterAudioUrl = (projectId, chapterId) =>
  `${BASE}/projects/${projectId}/chapters/${encodeURIComponent(chapterId)}/audio`

// Voice library
export const listLibraryVoices = () => request('GET', '/voice-library')
export const createLibraryVoice = ({ name, engine, provider_voice_id, reference_text, notes, speed, temperature, exaggeration, cfg_weight, file }) => {
  const fd = new FormData()
  fd.append('name', name)
  fd.append('engine', engine)
  fd.append('provider_voice_id', provider_voice_id || '')
  fd.append('reference_text', reference_text || '')
  fd.append('notes', notes || '')
  fd.append('speed', speed ?? 1.0)
  fd.append('temperature', temperature ?? 0.7)
  fd.append('exaggeration', exaggeration ?? 0.5)
  fd.append('cfg_weight', cfg_weight ?? 0.3)
  if (file) fd.append('file', file)
  return request('POST', '/voice-library', fd, true)
}
export const updateLibraryVoice = (id, updates) => request('PATCH', `/voice-library/${encodeURIComponent(id)}`, updates)
export const deleteLibraryVoice = (id) => request('DELETE', `/voice-library/${encodeURIComponent(id)}`)
export const addLibraryVoiceSample = (id, file, activate = true) => {
  const fd = new FormData()
  fd.append('activate', activate)
  fd.append('file', file)
  return request('POST', `/voice-library/${encodeURIComponent(id)}/samples`, fd, true)
}
export const setLibraryVoiceSample = (id, sampleFilename) =>
  request('POST', `/voice-library/${encodeURIComponent(id)}/samples/active`, { sample_filename: sampleFilename })
export const enhanceLibraryVoiceSample = (id, options = {}) =>
  request('POST', `/voice-library/${encodeURIComponent(id)}/samples/enhance`, {
    device: options.device ?? 'auto',
    nfe: options.nfe ?? 32,
    activate: options.activate ?? true,
  })
export const deleteLibraryVoiceSample = (id, sampleFilename) =>
  request('DELETE', `/voice-library/${encodeURIComponent(id)}/samples/${encodeURIComponent(sampleFilename)}`)
export const testDraftLibraryVoice = (
  { text, engine, provider_voice_id, reference_text, speed, temperature, exaggeration, cfg_weight, file },
  onProgress = null
) => {
  if (onProgress) onProgress({ progress: 5, message: `Synthesizing with ${engine || 'f5-tts'}…` })
  const fd = new FormData()
  fd.append('text', text)
  fd.append('engine', engine || 'f5-tts')
  fd.append('provider_voice_id', provider_voice_id || '')
  fd.append('reference_text', reference_text || '')
  fd.append('speed', speed ?? 1.0)
  fd.append('temperature', temperature ?? 0.7)
  fd.append('exaggeration', exaggeration ?? 0.5)
  fd.append('cfg_weight', cfg_weight ?? 0.3)
  fd.append('async_mode', 'true')
  if (file) fd.append('file', file)
  return fetchAsyncPreviewAudio(
    fetch(`${BASE}/voice-library/test-draft`, {
      method: 'POST',
      body: fd,
    }),
    '/voice-library/test-draft',
    onProgress,
  )
}
export const testLibraryVoice = (id, text, options = {}, onProgress = null) => {
  if (onProgress) onProgress({ progress: 5, message: 'Synthesizing preview…' })
  return fetchAsyncPreviewAudio(
    fetch(`${BASE}/voice-library/${encodeURIComponent(id)}/test`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, ...options, async_mode: true }),
    }),
    `/voice-library/${encodeURIComponent(id)}/test`,
    onProgress,
  )
}

// Voice samples
export const uploadVoiceSample = (projectId, file) => {
  const fd = new FormData()
  fd.append('file', file)
  return request('POST', `/projects/${projectId}/voices/upload`, fd, true)
}
export const listVoiceSamples = (projectId) => request('GET', `/projects/${projectId}/voices`)
export const deleteVoiceSample = (projectId, filename) =>
  request('DELETE', `/projects/${projectId}/voices/${encodeURIComponent(filename)}`)

// Exports
export const exportEpub = async (projectId) => {
  const res = await fetch(`${BASE}/projects/${projectId}/export/epub`, { method: 'POST' })
  handleUnauthorized(res, `/projects/${projectId}/export/epub`)
  return res
}
export const listExports = (projectId) => request('GET', `/projects/${projectId}/exports`)
export const deleteExport = (projectId, filename) =>
  request('DELETE', `/projects/${projectId}/exports/${encodeURIComponent(filename)}`)
export const downloadExportUrl = (projectId, filename) =>
  `${BASE}/projects/${projectId}/exports/${encodeURIComponent(filename)}`

// Audiobookshelf
export const getAbsLibraries = () => request('GET', '/audiobookshelf/libraries')
export const uploadToAbs = (projectId, libraryId, files) =>
  request('POST', `/projects/${projectId}/upload-to-abs`, { library_id: libraryId, files })

// Task polling
export const getTask = (taskId) => request('GET', `/tasks/${taskId}`)
export const submitTaskDecision = (taskId, action) =>
  request('POST', `/tasks/${encodeURIComponent(taskId)}/decision`, { action })
export async function pollTask(taskId, onProgress, intervalMs = DEFAULT_TASK_POLL_INTERVAL_MS) {
  return new Promise((resolve, reject) => {
    const iv = setInterval(async () => {
      try {
        const t = await getTask(taskId)
        onProgress(t)
        if (t.status === 'done') { clearInterval(iv); resolve(t) }
        if (t.status === 'cancelled') {
          clearInterval(iv)
          const err = new Error(t.message || 'Processing cancelled.')
          err.cancelled = true
          reject(err)
        }
        if (t.status === 'error') { clearInterval(iv); reject(new Error(t.message)) }
      } catch (e) { clearInterval(iv); reject(e) }
    }, intervalMs)
  })
}

// MCP Server
export const getMcpStatus = () => request('GET', '/mcp/status')
export const toggleMcp = (enabled) => request('POST', '/mcp/toggle', { enabled })
export const getMcpTokens = () => request('GET', '/mcp/tokens')
export const createMcpToken = (name) => request('POST', '/mcp/tokens', { name })
export const deleteMcpToken = (tokenId) => request('DELETE', `/mcp/tokens/${encodeURIComponent(tokenId)}`)
