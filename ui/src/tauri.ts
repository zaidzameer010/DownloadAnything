import type { TaskAction } from './status'
import type {
    AppSettings,
    DownloadReq,
    DownloadsSnapshot,
    EngineStatus,
    ExtractOptions,
    NameCheck,
    PageResult,
    ProbeFilterOptions,
    PushPayload,
    RequestContext,
    TorrentPreview,
    YtDlpInfo,
} from './types'

export type { PushPayload }

declare global {
    interface Window {
        __TAURI__?: {
            core: {
                invoke<T>(cmd: string, args?: Record<string, unknown>): Promise<T>
            }
            event?: {
                listen<T>(event: string, handler: (e: { payload: T }) => void): Promise<() => void>
            }
        }
    }
}

// ---- transport: Tauri IPC for shell features, one WebSocket for engine RPC ----
//
// Inside Tauri, backend_info() reads live credentials from SQLite. In Vite dev,
// the dev proxy injects both WS and /thumb tokens server-side (or paste once
// via ?token=<api token>, persisted in localStorage.downloadanythingToken).

function tauriInvoke<T>(cmd: string, args?: Record<string, unknown>): Promise<T> {
    const api = window.__TAURI__?.core.invoke
    if (!api) {
        return Promise.reject(new Error('Tauri runtime unavailable'))
    }
    return api<T>(cmd, args)
}

function token(): string {
    return localStorage.getItem('downloadanythingToken') ?? ''
}

function setApiToken(t: string) {
    localStorage.setItem('downloadanythingToken', t)
}

// Vite dev pairing: open /?token=<api token> once to store in localStorage.
{
    const t = new URLSearchParams(location.search).get('token')
    if (t) {
        setApiToken(t)
        history.replaceState(null, '', location.pathname)
    }
}

let wsPort = 16801
let thumbToken = ''

function wsUrl(): string {
    const t = token()
    const host = t ? `127.0.0.1:${wsPort}` : location.host || `127.0.0.1:${wsPort}`
    const isLoopback = host.startsWith('127.0.0.1') || host.startsWith('localhost')
    const proto = isLoopback ? 'ws' : location.protocol === 'https:' ? 'wss' : 'ws'
    const q = new URLSearchParams({ client: 'ui' })
    if (t) q.set('token', t)
    return `${proto}://${host}/ws?${q}`
}

/** Thumbnail proxy URL — avoids hotlink 403s by fetching through the backend. */
export function thumbUrl(url?: string | null, referer?: string | null): string {
    if (!url || url.startsWith('data:')) return url ?? ''
    if (!thumbToken) return url
    const base = inTauri() || token() ? `http://127.0.0.1:${wsPort}` : ''
    const q = new URLSearchParams({ u: url, token: thumbToken })
    if (referer) q.set('r', referer)
    return `${base}/thumb?${q.toString()}`
}

interface Pending {
    resolve: (v: unknown) => void
    reject: (e: Error) => void
    timer: ReturnType<typeof setTimeout>
}

let sock: WebSocket | null = null
let opening: Promise<void> | null = null
let nextId = 1
let retryTimer: ReturnType<typeof setTimeout> | null = null
let retries = 0
const pending = new Map<number, Pending>()
const pushListeners = new Set<(p: PushPayload) => void>()
const pendingPushes: PushPayload[] = []
const dlListeners = new Set<(s: DownloadsSnapshot) => void>()
const engListeners = new Set<(e: EngineStatus) => void>()
let lastDownloads: DownloadsSnapshot | null = null
let lastEngine: EngineStatus | null = null

let warnedNoToken = false
let warnedBadToken = false

// Inside the Tauri webview, fetch token+port over IPC once.
let backendInfo: Promise<void> | null = null

function ensureBackendInfo(): Promise<void> {
    if (!inTauri()) return Promise.resolve()
    backendInfo ??= tauriInvoke<{ token: string; port: number; thumbToken?: string }>(
        'backend_info',
    )
        .then((i) => {
            if (!i.token) throw new Error('backend is still starting')
            wsPort = i.port || 16801
            thumbToken = i.thumbToken || ''
            setApiToken(i.token)
        })
        .catch((e) => {
            backendInfo = null // backend still booting — retry on next connect
            throw e
        })
    return backendInfo
}

/** Dev/browser mode has no backend_info IPC — fetch the read token over the
 *  socket once it is open (and again after a rotation). */
function refreshThumbToken() {
    void rpc<{ token: string }>('thumb_token')
        .then((r) => {
            thumbToken = r.token
        })
        .catch(() => {})
}

function wsOpen(): Promise<void> {
    if (sock && sock.readyState === WebSocket.OPEN) return Promise.resolve()
    if (opening) return opening
    const p = (async () => {
        try {
            await ensureBackendInfo()
            await wsConnect()
        } catch (e) {
            scheduleReconnect()
            throw e
        } finally {
            opening = null
        }
    })()
    opening = p
    return p
}

function wsConnect(): Promise<void> {
    if (!token() && !warnedNoToken && !inTauri()) {
        warnedNoToken = true
        console.error(
            '[downloadanything] no api token — use the Vite dev proxy or open with ?token=<api token>',
        )
    }
    return new Promise((resolve, reject) => {
        let settled = false
        let opened = false
        const ws = new WebSocket(wsUrl())
        sock = ws
        ws.onopen = () => {
            if (sock !== ws) {
                ws.close()
                return
            }
            retries = 0
            settled = true
            opened = true
            resolve()
            if (!thumbToken) refreshThumbToken()
        }
        ws.onmessage = (ev) => {
            if (sock !== ws) return
            let msg: {
                id?: number
                result?: unknown
                error?: { code?: string; message?: string }
                type?: string
                payload?: unknown
            }
            try {
                msg = JSON.parse(ev.data as string)
            } catch {
                return
            }
            if (!msg || typeof msg !== 'object') return
            if (msg.type === 'downloadanything-push' && msg.payload) {
                const payload = msg.payload as PushPayload
                if (pushListeners.size === 0) pendingPushes.push(payload)
                else
                    pushListeners.forEach((cb) => {
                        cb(payload)
                    })
                return
            }
            if (msg.type === 'downloads-snapshot') {
                const snapshot = msg.payload as DownloadsSnapshot
                lastDownloads = snapshot
                dlListeners.forEach((cb) => {
                    cb(snapshot)
                })
                return
            }
            if (msg.type === 'engine-status') {
                const status = msg.payload as EngineStatus
                lastEngine = status
                engListeners.forEach((cb) => {
                    cb(status)
                })
                return
            }
            if (typeof msg.id === 'number') {
                const p = pending.get(msg.id)
                if (p) {
                    pending.delete(msg.id)
                    clearTimeout(p.timer)
                    if (msg.error !== undefined) {
                        p.reject(new Error(msg.error.message || 'request failed'))
                    } else p.resolve(msg.result)
                }
            }
        }
        ws.onerror = () => {
            if (!settled) {
                settled = true
                if (sock === ws) sock = null
                ws.close()
                reject(new Error('ws connect failed'))
                return
            }
            // Leave sock set so onclose runs its pending-rejection path.
            if (sock === ws) ws.close()
        }
        ws.onclose = (ev) => {
            if (!settled) {
                settled = true
                reject(new Error(`ws closed before open: ${ev.code}`))
            }
            if (sock !== ws) return
            sock = null
            opening = null
            // 4401 = backend rejected the token — reconnecting won't help unless in Tauri where token can refresh.
            const fatal = ev.code === 4401 && !inTauri()
            if (fatal && !warnedBadToken) {
                warnedBadToken = true
                console.error(
                    `[downloadanything] websocket rejected (code ${ev.code}) — bad or missing ` +
                        'api token; open this page with ?token=<api token> once',
                )
            }
            const err = new Error('backend connection lost')
            pending.forEach((p) => {
                clearTimeout(p.timer)
                p.reject(err)
            })
            pending.clear()
            if (!fatal) {
                if (inTauri() && (ev.code === 4401 || (!opened && ev.code === 1006))) {
                    backendInfo = null
                }
                scheduleReconnect()
            }
        }
    })
}

function scheduleReconnect() {
    const listeners = pushListeners.size + dlListeners.size + engListeners.size
    if (retryTimer || listeners === 0) return
    // Lazy: only keep the socket alive while something listens for events —
    // commands reconnect on demand.
    const delay = Math.min(1000 * 2 ** retries++, 15000)
    retryTimer = setTimeout(() => {
        retryTimer = null
        wsOpen().catch(() => {})
    }, delay)
}

async function rpc<T>(
    method: string,
    params?: Record<string, unknown>,
    timeoutMs = 30_000,
): Promise<T> {
    await wsOpen()
    const ws = sock
    if (!ws || ws.readyState !== WebSocket.OPEN) {
        throw new Error('backend connection lost')
    }
    const id = nextId++
    return new Promise<T>((resolve, reject) => {
        const timer = setTimeout(() => {
            pending.delete(id)
            reject(new Error(`RPC timeout for '${method}'`))
        }, timeoutMs)
        pending.set(id, {
            resolve: resolve as (v: unknown) => void,
            reject,
            timer,
        })
        try {
            ws.send(JSON.stringify({ id, method, params: params ?? {} }))
        } catch (e) {
            pending.delete(id)
            clearTimeout(timer)
            reject(e instanceof Error ? e : new Error(String(e)))
        }
    })
}

export const inTauri = () => !!window.__TAURI__?.core?.invoke

export function extractMedia(urls: string[], options: ExtractOptions): Promise<PageResult[]> {
    return rpc<PageResult[]>('extract_media', { urls, options }, 120_000)
}

export function refilterProbe(
    items: PageResult['items'],
    extractor: string | undefined,
    options: ProbeFilterOptions,
): Promise<{ items: PageResult['items'] }> {
    return rpc('refilter_probe', { items, extractor, options }, 10_000)
}

export const getAppSettings = () => rpc<AppSettings>('get_app_settings')

/** Factory defaults — the backend owns the settings schema, so the UI's
 *  reset cannot drift from what a fresh install gets. */
export const getDefaultSettings = () => rpc<AppSettings>('default_app_settings')

/** Sends the whole settings object — omitted keys reset to backend
 *  defaults (AppSettings.from_dict), so {} restores factory settings. */
export function saveAppSettings(settings: Partial<AppSettings>) {
    return rpc<void>('save_app_settings', { settings })
}

export async function regenerateTokens() {
    const s = await rpc<AppSettings>('regenerate_tokens')
    if (s.apiToken) {
        setApiToken(s.apiToken)
        refreshThumbToken()
    }
    return s
}

export const engineStatus = () => rpc<EngineStatus>('engine_status')

export const getYtDlpInfo = () => rpc<YtDlpInfo>('ytdlp_info')

export function downloadControl(gid: string, action: TaskAction) {
    return rpc<unknown>('download_control', { gid, action })
}

export function addDownload(req: DownloadReq) {
    return rpc<{ gid: string }>('add_download', { req }).then((r) => r.gid)
}

/** Pre-flight filename collision probe — output dir on disk + the task
 *  list — before a download is added. */
export function checkDownloadName(req: DownloadReq) {
    return rpc<NameCheck>('check_download_name', { req })
}

/** Describe a .torrent (URL or base64 bytes) without adding it — the picker
 *  previews the file list and echoes `torrent` back on the add. */
export function inspectTorrent(args: {
    url?: string
    data?: string
    referer?: string
    contexts?: RequestContext[]
}) {
    return rpc<TorrentPreview>('inspect_torrent', args)
}

/** Apply the picker's file selection to a magnet parked by pause-metadata
 *  and start its download. */
export function setTorrentFiles(gid: string, indices: number[]) {
    return rpc<{ ok: boolean; selectFile: string }>('set_torrent_files', {
        gid,
        indices,
    })
}

/** UI-side failures land in downloadanything.log next to the backend's. Fire-and-forget. */
export function logError(context: string, e: unknown) {
    console.error(`[${context}]`, e)
    const detail = e instanceof Error ? e.stack || e.message : String(e)
    rpc('log_ui_error', { message: `${context}: ${detail}` }).catch(() => {})
}

/** Server-pushed events — WS frames only, the single realtime channel the
 *  backend has. Returns the unsubscribe fn. */
async function listen<T>(set: Set<(v: T) => void>, cb: (v: T) => void): Promise<() => void> {
    set.add(cb)
    wsOpen().catch(() => {})
    return () => {
        set.delete(cb)
    }
}

/** Extension → ws `push` method → "downloadanything-push". Frames that land
 *  between socket open and this registration are drained on subscribe. */
export const onPush = (cb: (p: PushPayload) => void) => {
    pushListeners.add(cb)
    let queued = pendingPushes.shift()
    while (queued) {
        cb(queued)
        queued = pendingPushes.shift()
    }
    wsOpen().catch(() => {})
    return () => {
        pushListeners.delete(cb)
    }
}

/** Live task-state snapshots broadcast by the backend. */
export const onDownloads = (cb: (s: DownloadsSnapshot) => void) => {
    if (lastDownloads) cb(lastDownloads)
    return listen(dlListeners, cb)
}

export const onEngine = (cb: (e: EngineStatus) => void) => {
    if (lastEngine) cb(lastEngine)
    return listen(engListeners, cb)
}

/** Best-effort window raise when a push arrives while unfocused. */
export async function focusWindow() {
    if (!inTauri()) return
    try {
        await tauriInvoke<void>('focus_window')
    } catch {
        /* focus is best-effort */
    }
}

/** Payload of `downloadanything-update-ready` — emitted by the Rust updater task after a
 *  newer release was downloaded and installed. */
export interface UpdateReady {
    version: string
}

/** Fires once per launch when an update has been installed — the banner owns
 *  the restart since it kills the Python backend. */
export function onUpdateReady(cb: (u: UpdateReady) => void): Promise<() => void> {
    const listen = window.__TAURI__?.event?.listen
    if (!listen) return Promise.resolve(() => {})
    return listen<UpdateReady>('downloadanything-update-ready', (e) => cb(e.payload))
}

/** Restarts the app to apply an installed update. */
export function restartApp() {
    return tauriInvoke<void>('restart_app')
}

/** Registers the login item; a background launch starts the engine hidden. */
export function setAutostart(enabled: boolean) {
    return tauriInvoke<boolean>('set_autostart', { enabled })
}

/** OS-opened .torrent files (double-click / drop on the app icon) while the
 *  app was already running — the event only says "drain the queue". */
export function onTorrentFiles(cb: () => void): Promise<() => void> {
    const listen = window.__TAURI__?.event?.listen
    if (!listen) return Promise.resolve(() => {})
    return listen('downloadanything-torrent-files', () => cb())
}

/** .torrent paths queued before the webview could listen (cold start). */
export function takePendingTorrents() {
    return tauriInvoke<string[]>('take_pending_torrents')
}

/** Reads an OS-opened .torrent path for the inspect card. */
export function readTorrentFile(path: string) {
    return tauriInvoke<number[]>('read_torrent_file', { path })
}

export interface BrowserInfo {
    id: string
    name: string
    path: string
    running: boolean
}

export interface ExtensionSetup {
    path: string
    browsers: BrowserInfo[]
}

export interface InstallOutcome {
    sessionLoad: boolean
    needsRestart: boolean
}

/** Bundled extension folder plus every Chromium-based browser found locally. */
export function extensionSetup() {
    return tauriInvoke<ExtensionSetup>('extension_setup')
}

/** Opens the browser's extensions page and reveals the bundled folder. */
export function installExtension(id: string) {
    return tauriInvoke<InstallOutcome>('install_extension', { id })
}

/** Quits the browser, then relaunches it with the extension loaded. */
export function restartBrowserWithExtension(id: string) {
    return tauriInvoke<InstallOutcome>('restart_browser_with_extension', { id })
}

/** Reveals the bundled extension folder in Finder/Explorer. */
export function revealExtension() {
    return tauriInvoke<void>('reveal_extension')
}

// ---- app-icon speed readout (Tauri only) ----
// macOS shows the rate as dock badge text ("↓2.1M"); Windows has no text
// overlay — the taskbar corner shows a 32px tile rasterized here.

let overlayCanvas: HTMLCanvasElement | null = null

/** 32px rounded tile — white rate on black. */
function overlayImage(dl: string | null) {
    if (!dl) return null
    const size = 32
    if (!overlayCanvas) {
        overlayCanvas = Object.assign(document.createElement('canvas'), {
            width: size,
            height: size,
        })
    }
    const canvas = overlayCanvas
    const ctx = canvas.getContext('2d')
    if (!ctx) return null
    ctx.clearRect(0, 0, size, size)
    ctx.fillStyle = '#000'
    ctx.beginPath()
    ctx.roundRect(0, 0, size, size, 8)
    ctx.fill()
    ctx.fillStyle = '#fff'
    ctx.font = 'bold 13px system-ui, sans-serif'
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    ctx.fillText(`↓${dl}`, size / 2, size / 2)
    const { data } = ctx.getImageData(0, 0, size, size)
    return { rgba: Array.from(data), width: size, height: size }
}

let speedIconKey = ''

/** Live download rate on the app icon — macOS dock badge text, Windows
 *  taskbar overlay icon. Arg is a compact rate ("2.1M"); null clears. No-op
 *  in a plain browser. */
export function setSpeedIndicator(download: string | null) {
    if (!inTauri()) return
    const key = download ?? ''
    if (key === speedIconKey) return
    speedIconKey = key
    const icon = overlayImage(download)
    tauriInvoke('set_speed_indicator', {
        badge: download ? `↓${download}` : null,
        icon: icon?.rgba ?? null,
        width: icon?.width ?? 0,
        height: icon?.height ?? 0,
    }).catch(() => {})
}
