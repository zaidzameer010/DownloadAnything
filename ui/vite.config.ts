import { execFileSync } from 'node:child_process'
import { createHmac } from 'node:crypto'
import { statSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'
import babel from '@rolldown/plugin-babel'
import tailwindcss from '@tailwindcss/vite'
import react, { reactCompilerPreset } from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

function dataDir(): string {
    if (process.env.DOWNLOADANYTHING_DATA_DIR) {
        return process.env.DOWNLOADANYTHING_DATA_DIR
    }
    const home = homedir()
    if (process.platform === 'darwin') {
        return join(home, 'Library/Application Support/DownloadAnything')
    }
    if (process.platform === 'win32') {
        return join(process.env.APPDATA || join(home, 'AppData/Roaming'), 'DownloadAnything')
    }
    return join(process.env.XDG_DATA_HOME || join(home, '.local/share'), 'DownloadAnything')
}

type ApiSettings = { apiToken: string; thumbToken: string; apiPort: number; mtimeMs: number }

let cachedSettings: ApiSettings | null = null

function apiSettings(): ApiSettings {
    const db = join(dataDir(), 'downloadanything.db')
    let mtimeMs = 0
    try {
        mtimeMs = statSync(db).mtimeMs
    } catch {
        // Backend has not written its settings row yet.
    }
    if (cachedSettings && cachedSettings.mtimeMs === mtimeMs) return cachedSettings
    try {
        const raw = execFileSync(
            'sqlite3',
            ['-readonly', db, 'SELECT doc FROM settings WHERE id = 1'],
            {
                stdio: ['ignore', 'pipe', 'ignore'],
            },
        ).toString()
        const doc = JSON.parse(raw.trim() || '{}') as { apiToken?: string; apiPort?: number }
        const apiToken = doc.apiToken ?? ''
        const thumbToken = apiToken
            ? createHmac('sha256', apiToken).update('thumb').digest('hex')
            : ''
        cachedSettings = {
            apiToken,
            thumbToken,
            apiPort: Number(doc.apiPort) || 16801,
            mtimeMs,
        }
    } catch {
        cachedSettings = { apiToken: '', thumbToken: '', apiPort: 16801, mtimeMs }
    }
    return cachedSettings
}

const initialSettings = apiSettings()

export default defineConfig({
    plugins: [react(), babel({ presets: [reactCompilerPreset()] }), tailwindcss()],
    server: {
        proxy: {
            '/ws': {
                target: `ws://127.0.0.1:${initialSettings.apiPort}`,
                ws: true,
                rewrite: (p) => {
                    const url = new URL(p, 'http://localhost')
                    url.searchParams.set('token', apiSettings().apiToken)
                    return `${url.pathname}${url.search}`
                },
            },
            '/thumb': {
                target: `http://127.0.0.1:${initialSettings.apiPort}`,
                rewrite: (p) => {
                    const url = new URL(p, 'http://localhost')
                    const token = apiSettings().thumbToken
                    if (token) url.searchParams.set('token', token)
                    return `${url.pathname}${url.search}`
                },
            },
        },
    },
})
