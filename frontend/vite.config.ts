import { createRequire } from 'node:module'
import { readdirSync, readFileSync } from 'node:fs'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'
import fs from 'fs'
import type { Connect, Plugin } from 'vite'
import { browserBaseline } from './scripts/browserBaseline'

// Backend port for dev server proxy (default: 8000)
const backendPort = process.env.BACKEND_PORT || '8000'
const backendUrl = `http://localhost:${backendPort}`

// Absolute path to the gcode_viewer directory at the repo root
const gcodeViewerDir = path.resolve(__dirname, '../gcode_viewer')

// MIME types for static files served from gcode_viewer/
const MIME: Record<string, string> = {
  '.html': 'text/html; charset=utf-8',
  '.js':   'application/javascript',
  '.css':  'text/css',
  '.obj':  'model/obj',
  '.mtl':  'model/mtl',
  '.png':  'image/png',
  '.jpg':  'image/jpeg',
  '.svg':  'image/svg+xml',
  '.json': 'application/json',
  '.woff': 'font/woff',
  '.woff2':'font/woff2',
}

/**
 * Vite dev-server plugin: serves ../gcode_viewer/ at /gcode-viewer/
 * without needing a proxy to uvicorn.  In production uvicorn handles it
 * via the StaticFiles mount in main.py.
 */
function serveGcodeViewer() {
  return {
    name: 'serve-gcode-viewer',
    configureServer(server: { middlewares: Connect.Server }) {
      let root: string
      try {
        root = fs.realpathSync(gcodeViewerDir)
      } catch {
        return
      }

      const isUnderRoot = (file: string) => {
        const relative = path.relative(root, file)
        return relative !== '..' && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative)
      }

      const readAsset = (name: string) => {
        const candidate = path.resolve(root, `.${name}`)
        if (!isUnderRoot(candidate)) return

        try {
          const file = fs.realpathSync(candidate)
          if (!isUnderRoot(file) || !fs.statSync(file).isFile()) return
          const extension = path.extname(file).toLowerCase()
          return { body: fs.readFileSync(file), type: MIME[extension] ?? 'application/octet-stream' }
        } catch {
          return
        }
      }

      server.middlewares.use((req, res, next) => {
        const [pathname] = (req.url ?? '').split('?', 1)
        const prefix = '/gcode-viewer'
        if (pathname !== prefix && !pathname.startsWith(`${prefix}/`)) return next()

        let relative: string
        try {
          relative = decodeURIComponent(pathname.slice(prefix.length))
        } catch {
          res.statusCode = 400
          res.end()
          return
        }

        // Keep the SPA fallback inside the same canonical directory.
        const asset = readAsset(relative) ?? readAsset('/index.html')
        if (!asset) return next()
        res.setHeader('Content-Type', asset.type)
        res.end(asset.body)
      })
    },
  }
}

function emitLocaleAssetManifest(): Plugin {
  return {
    name: 'emit-locale-asset-manifest',
    generateBundle(_options, bundle) {
      const localeAssets = Object.values(bundle)
        .filter((output) => output.type === 'chunk'
          && Object.keys(output.modules).some((moduleId) => moduleId.includes('/src/i18n/locales/')))
        .map((output) => `/${output.fileName}`)
        .sort()

      this.emitFile({
        type: 'asset',
        fileName: 'locale-assets.json',
        source: JSON.stringify(localeAssets),
      })
    },
  }
}

// pdf.js keeps these out of its bundle and fetches them at runtime (#2976):
// CJK text needs the CMaps, non-embedded fonts the standard font files, and
// JPEG2000/JBIG2 images and ICC colour the wasm decoders. Published under the
// bundle's own assets directory so the existing /assets mount serves them —
// PdfPreviewModal builds the matching URLs from its PDFJS_ASSET_BASE.
const PDFJS_RUNTIME_DIRS = ['cmaps', 'iccs', 'standard_fonts', 'wasm']
const PDFJS_RUNTIME_PREFIX = 'assets/pdfjs'

/** Publish pdf.js's runtime data directories next to the bundle. */
function pdfjsRuntimeAssets(): Plugin {
  const require = createRequire(__filename)
  const packageDir = path.dirname(require.resolve('pdfjs-dist/package.json'))
  // Published path -> file on disk. Built once, and used as an allowlist by
  // the dev-server handler so no request can escape the package directory.
  const files = new Map<string, string>()
  for (const dir of PDFJS_RUNTIME_DIRS) {
    for (const entry of readdirSync(path.join(packageDir, dir), { withFileTypes: true })) {
      if (!entry.isFile()) continue
      files.set(`${PDFJS_RUNTIME_PREFIX}/${dir}/${entry.name}`, path.join(packageDir, dir, entry.name))
    }
  }

  return {
    name: 'printops:pdfjs-runtime-assets',
    generateBundle() {
      for (const [fileName, source] of files) {
        this.emitFile({ type: 'asset', fileName, source: readFileSync(source) })
      }
    },
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        const source = files.get((req.url ?? '').split('?')[0].replace(/^\//, ''))
        if (!source) return next()
        res.setHeader('Content-Type', source.endsWith('.wasm') ? 'application/wasm' : source.endsWith('.js') ? 'application/javascript' : 'application/octet-stream')
        res.end(readFileSync(source))
      })
    },
  }
}

export default defineConfig({
  // Default base ('/') emits absolute asset URLs (/assets/...). Required so
  // deep SPA routes (camera popup at /camera/<id>, /projects/<id>, kiosk
  // /spoolbuddy/ams, refresh on any nested route) resolve their <script>
  // and <link> tags to /assets/... instead of /<route-prefix>/assets/...,
  // which the SPA fallback would otherwise return as text/html and the
  // browser would refuse to execute (#1221). The earlier `base: ''` partial
  // fix for subpath reverse proxies (#1195, wontfix) is reverted — that
  // audience uses NPM + Cloudflare Tunnel at a real domain per the
  // documented workaround, which doesn't depend on this setting.
  plugins: [react(), pdfjsRuntimeAssets(), serveGcodeViewer(), emitLocaleAssetManifest(), browserBaseline()],
  build: {
    target: ['chrome111', 'edge111', 'firefox114', 'safari16', 'ios16'],
    outDir: '../static',
    emptyOutDir: true,
    chunkSizeWarningLimit: 3000,
  },
  worker: {
    format: 'es',
    // PDF.js also dynamically imports this module when native workers fail.
    plugins: () => [{
      name: 'preserve-worker-module-exports',
      options: (options) => ({ ...options, preserveEntrySignatures: 'strict' }),
    }],
  },
  server: {
    host: '0.0.0.0',
    proxy: {
      '^/api/v1/ws(?:[?]|$)': {
        target: backendUrl,
        ws: true,
        changeOrigin: true,
      },
      '/api': {
        target: backendUrl,
        // Keep the browser-facing Host for the backend's strict Origin check.
        changeOrigin: false,
      },
    },
  },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
})
