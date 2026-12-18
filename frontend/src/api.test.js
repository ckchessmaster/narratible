// Node-test coverage for the async preview flow and HTTP error formatting.
// Run with: npm test  (node --test src/)
import test from 'node:test'
import assert from 'node:assert/strict'

import {
  formatHttpErrorMessage,
  ttsPreview,
  testDraftLibraryVoice,
  testLibraryVoice,
} from './api.js'

const CLOUDFLARE_520_HTML =
  '<!DOCTYPE html><html><head><title>chriskingdon.com | 520: Web server is returning an unknown error</title></head><body><div id="cf-wrapper">...</div></body></html>'

function okJson(data, status = 200) {
  return {
    ok: true,
    status,
    statusText: '',
    json: async () => data,
    text: async () => JSON.stringify(data),
  }
}

function errorResponse(status, statusText, body) {
  return {
    ok: false,
    status,
    statusText,
    json: async () => {
      throw new SyntaxError('not json')
    },
    text: async () => body,
  }
}

// Routes are matched by substring against the request URL, in order.
function installFetchStub(routes) {
  const calls = []
  const stub = async (url, opts = {}) => {
    calls.push({ url, opts })
    for (const [pattern, handler] of routes) {
      if (url.includes(pattern)) return handler(url, opts)
    }
    throw new Error(`unexpected fetch: ${url}`)
  }
  stub.calls = calls
  const original = globalThis.fetch
  globalThis.fetch = stub
  return {
    calls,
    restore: () => {
      globalThis.fetch = original
    },
  }
}

// Happy-path routes for a 202-then-poll-then-audio preview flow. The task
// reports "running" once, then "done" (pollTask's first tick lands ~350 ms in).
// Order matters: "preview-audio/" must be checked before "tts/preview",
// since the audio URL contains the POST URL as a substring.
function previewRoutes({ taskId = 'task-1' } = {}) {
  const audioUrl = `/api/tts/preview-audio/${taskId}`
  let taskPolls = 0
  return [
    ['preview-audio/', () => ({ ok: true, status: 200, statusText: '', blob: async () => new Blob(['audio']) })],
    ['/tasks/', () => {
      taskPolls += 1
      return okJson(
        taskPolls === 1
          ? { status: 'running', message: 'Synthesizing…', progress: 42 }
          : { status: 'done', message: 'Preview ready.', progress: 100 },
      )
    }],
    ['voice-library/test-draft', () => okJson({ task_id: taskId, audio_url: audioUrl }, 202)],
    ['voice-library/', () => okJson({ task_id: taskId, audio_url: audioUrl }, 202)],
    ['tts/preview', () => okJson({ task_id: taskId, audio_url: audioUrl }, 202)],
  ]
}

test('ttsPreview awaits the POST promise and resolves with the audio response', async () => {
  const stub = installFetchStub(previewRoutes())
  try {
    const progressUpdates = []
    const response = await ttsPreview(
      'proj-1', 'Hello.', 'edge-tts', 'en-US-AriaNeural', 1.0, {}, null,
      (task) => progressUpdates.push(task),
    )
    assert.equal(response.ok, true)
    // The POST body opts into async_mode and no longer holds the request open.
    const postCall = stub.calls.find((call) => call.url.includes('tts/preview'))
    const body = JSON.parse(postCall.opts.body)
    assert.equal(body.async_mode, true)
    // Progress from the task poll is forwarded to the caller.
    assert.ok(progressUpdates.some((task) => task.status === 'done'))
    // The audio was fetched from the returned audio_url.
    assert.ok(stub.calls.some((call) => call.url === '/api/tts/preview-audio/task-1'))
  } finally {
    stub.restore()
  }
})

test('ttsPreview surfaces Cloudflare HTML errors as concise messages', async () => {
  const stub = installFetchStub([
    ['tts/preview', () => errorResponse(520, '', CLOUDFLARE_520_HTML)],
  ])
  try {
    await assert.rejects(
      ttsPreview('proj-1', 'Hello.', 'f5-tts', 'af_heart', 1.0),
      /HTTP 520: Web server is returning an unknown error/,
    )
  } finally {
    stub.restore()
  }
})

test('ttsPreview surfaces errors from the audio fetch', async () => {
  const stub = installFetchStub([
    ['preview-audio/', () => errorResponse(404, 'Not Found', 'Preview audio is no longer available.')],
    ['tts/preview', () => okJson({ task_id: 'task-9', audio_url: '/api/tts/preview-audio/task-9' }, 202)],
    ['/tasks/', () => okJson({ status: 'done', message: 'Preview ready.', progress: 100 })],
  ])
  try {
    await assert.rejects(
      ttsPreview('proj-1', 'Hello.', 'edge-tts', 'af_heart', 1.0),
      /Preview audio is no longer available/,
    )
  } finally {
    stub.restore()
  }
})

test('ttsPreview rejects when the task ends in error', async () => {
  const stub = installFetchStub([
    ['tts/preview', () => okJson({ task_id: 'task-err', audio_url: '/api/tts/preview-audio/task-err' }, 202)],
    ['/tasks/', () => okJson({ status: 'error', message: 'engine exploded', progress: 0 })],
  ])
  try {
    await assert.rejects(ttsPreview('proj-1', 'Hello.', 'edge-tts', 'af_heart', 1.0), /engine exploded/)
  } finally {
    stub.restore()
  }
})

test('testDraftLibraryVoice sends async_mode and resolves with the audio response', async () => {
  const stub = installFetchStub(previewRoutes({ taskId: 'draft-1' }))
  try {
    const response = await testDraftLibraryVoice(
      { text: 'Hello.', engine: 'edge-tts', provider_voice_id: 'en-US-AriaNeural' },
      null,
    )
    assert.equal(response.ok, true)
    const postCall = stub.calls.find((call) => call.url.includes('voice-library/test-draft'))
    assert.equal(postCall.opts.body.get('async_mode'), 'true')
  } finally {
    stub.restore()
  }
})

test('testLibraryVoice sends async_mode and resolves with the audio response', async () => {
  const stub = installFetchStub(previewRoutes({ taskId: 'lib-1' }))
  try {
    const response = await testLibraryVoice('voice-1', 'Hello.', {}, null)
    assert.equal(response.ok, true)
    const postCall = stub.calls.find((call) => call.url.includes('voice-library/voice-1/test'))
    const body = JSON.parse(postCall.opts.body)
    assert.equal(body.async_mode, true)
  } finally {
    stub.restore()
  }
})

test('formatHttpErrorMessage summarizes proxy pages and JSON errors', () => {
  assert.equal(
    formatHttpErrorMessage(520, '', CLOUDFLARE_520_HTML),
    'HTTP 520: Web server is returning an unknown error',
  )
  assert.equal(
    formatHttpErrorMessage(400, 'Bad Request', JSON.stringify({ detail: 'Reference audio is required.' })),
    'Reference audio is required.',
  )
  assert.equal(
    formatHttpErrorMessage(502, 'Bad Gateway', '<html><head><title>502 Bad Gateway</title></head><body>nginx</body></html>'),
    'HTTP 502: 502 Bad Gateway',
  )
  assert.equal(
    formatHttpErrorMessage(500, 'Internal Server Error', ''),
    'HTTP 500: Internal Server Error',
  )
  assert.equal(formatHttpErrorMessage(500, '', 'x'.repeat(500)).length, 301)
  assert.equal(formatHttpErrorMessage(500, '', 'plain error'), 'plain error')
})