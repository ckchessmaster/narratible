import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import process from 'node:process'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

function readRepoVersion() {
  try {
    const configDir = path.dirname(fileURLToPath(import.meta.url))
    const versionFile = path.resolve(configDir, '..', 'VERSION')
    const raw = fs.readFileSync(versionFile, 'utf8').trim()
    return raw || 'dev'
  } catch {
    return 'dev'
  }
}

function versionManifestPlugin() {
  const buildId = `${Date.now().toString(36)}-${crypto.randomBytes(4).toString('hex')}`
  const version = (
    process.env.VITE_APP_VERSION ||
    process.env.APP_VERSION ||
    readRepoVersion()
  ).trim() || 'dev'
  const builtAt = new Date().toISOString()
  const manifestJson = JSON.stringify({ buildId, version, builtAt }, null, 2)

  return {
    name: 'narratible-version-manifest',
    config() {
      const define = {
        'import.meta.env.VITE_BUILD_ID': JSON.stringify(buildId),
      }
      if (!process.env.VITE_APP_VERSION && version) {
        define['import.meta.env.VITE_APP_VERSION'] = JSON.stringify(version)
      }
      return { define }
    },
    generateBundle() {
      this.emitFile({
        type: 'asset',
        fileName: 'version.json',
        source: manifestJson,
      })
    },
    configureServer(server) {
      server.middlewares.use('/version.json', (req, res, next) => {
        if (req.method !== 'GET' && req.method !== 'HEAD') {
          return next()
        }
        res.statusCode = 200
        res.setHeader('Content-Type', 'application/json; charset=utf-8')
        res.setHeader('Cache-Control', 'no-cache, no-store, must-revalidate')
        res.setHeader('Pragma', 'no-cache')
        res.setHeader('Expires', '0')
        res.end(req.method === 'HEAD' ? undefined : manifestJson)
      })
    },
  }
}

export default defineConfig({
  plugins: [react(), versionManifestPlugin()],
  server: {
    proxy: {
      '/api': 'http://localhost:8000',
    },
  },
})
