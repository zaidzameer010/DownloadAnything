// Single-flight multiplexed WebSocket RPC client and live config cache.

const { DEFAULT_API_PORT } = globalThis.DOWNLOADANYTHING_TAXONOMY
const DEFAULT_CONFIG = { apiPort: DEFAULT_API_PORT, apiToken: '' }
const CONNECT_TIMEOUT_MS = 10_000
const RPC_TIMEOUT_MS = 30_000
const IDLE_TIMEOUT_MS = 12_000

let cachedConfig = null
let activeWs = null
let activeWsPromise = null
let idleTimer = null
let nextReqId = 1
const pending = new Map()

async function getConfig() {
    if (cachedConfig) return cachedConfig
    const stored = await chrome.storage.local.get(DEFAULT_CONFIG)
    cachedConfig = {
        apiPort: Number(stored.apiPort) || DEFAULT_CONFIG.apiPort,
        apiToken: (stored.apiToken || '').trim(),
    }
    return cachedConfig
}

function closeActiveSocket(reason = 'idle') {
    if (idleTimer) {
        clearTimeout(idleTimer)
        idleTimer = null
    }
    if (activeWs) {
        const ws = activeWs
        activeWs = null
        try {
            ws.close(1000, reason)
        } catch {}
    }
    activeWsPromise = null
    for (const req of pending.values()) {
        clearTimeout(req.timer)
        req.reject(new Error(`socket closed (${reason})`))
    }
    pending.clear()
}

function resetIdleTimer() {
    if (idleTimer) clearTimeout(idleTimer)
    idleTimer = setTimeout(() => {
        if (pending.size === 0) closeActiveSocket('idle timeout')
        else resetIdleTimer()
    }, IDLE_TIMEOUT_MS)
}

async function getConnectedSocket() {
    const config = await getConfig()
    if (!config.apiToken) {
        throw new Error('No API token configured — paste it in the extension options')
    }
    if (activeWs && activeWs.readyState === WebSocket.OPEN) {
        resetIdleTimer()
        return activeWs
    }
    if (activeWsPromise) return activeWsPromise

    activeWsPromise = new Promise((resolve, reject) => {
        const wsUrl = `ws://127.0.0.1:${config.apiPort}/ws?token=${encodeURIComponent(config.apiToken)}`
        const ws = new WebSocket(wsUrl)
        activeWs = ws
        let settled = false

        const timeout = setTimeout(() => {
            if (settled) return
            settled = true
            if (activeWs === ws) {
                activeWs = null
                activeWsPromise = null
            }
            try {
                ws.close()
            } catch {}
            reject(new Error('Connection timed out — is DownloadAnything running?'))
        }, CONNECT_TIMEOUT_MS)

        ws.onopen = () => {
            if (settled || activeWs !== ws) {
                ws.close()
                return
            }
            settled = true
            clearTimeout(timeout)
            activeWs = ws
            activeWsPromise = null
            resetIdleTimer()
            resolve(ws)
        }

        ws.onclose = (ev) => {
            const errMsg =
                ev.code === 4401
                    ? 'Bad API token — check it in the extension options'
                    : `Connection closed (${ev.code})`
            if (!settled) {
                settled = true
                clearTimeout(timeout)
                reject(new Error(errMsg))
            }
            if (activeWs !== ws) return
            for (const req of pending.values()) {
                clearTimeout(req.timer)
                req.reject(new Error(errMsg))
            }
            pending.clear()
            activeWs = null
            activeWsPromise = null
        }

        ws.onerror = () => {
            if (!settled) {
                settled = true
                clearTimeout(timeout)
                if (activeWs === ws) {
                    activeWs = null
                    activeWsPromise = null
                }
                try {
                    ws.close()
                } catch {}
                reject(
                    new Error(
                        `Failed to connect to DownloadAnything on port ${config.apiPort} — is DownloadAnything running?`,
                    ),
                )
                return
            }
            if (activeWs === ws) closeActiveSocket('socket error')
        }

        ws.onmessage = (ev) => {
            if (activeWs !== ws) return
            let data
            try {
                data = JSON.parse(ev.data)
            } catch {
                return
            }
            if (!data || typeof data.id !== 'number') return
            resetIdleTimer()
            const req = pending.get(data.id)
            if (!req) return
            pending.delete(data.id)
            clearTimeout(req.timer)
            if (data.error !== undefined) {
                const msg =
                    typeof data.error === 'string'
                        ? data.error
                        : data.error?.message || JSON.stringify(data.error)
                req.reject(new Error(msg))
            } else {
                req.resolve(data.result)
            }
        }
    })

    return activeWsPromise
}

async function rpc(method, params = {}) {
    const ws = await getConnectedSocket()
    const id = nextReqId++
    return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
            pending.delete(id)
            closeActiveSocket('rpc timeout')
            reject(new Error(`RPC timeout for '${method}'`))
        }, RPC_TIMEOUT_MS)
        pending.set(id, { resolve, reject, timer })
        try {
            ws.send(JSON.stringify({ id, method, params }))
        } catch (err) {
            pending.delete(id)
            clearTimeout(timer)
            reject(err)
        }
    })
}

chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== 'local') return
    cachedConfig = null
    if (changes.apiPort || changes.apiToken) {
        closeActiveSocket('config changed')
    }
})
