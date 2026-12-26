// DownloadAnything extension service worker (MV3).
// Orchestrates capture storage, webRequest header correlation, download takeover,
// context menus, action pushes, and tab badges using taxonomy.js, classify.js, rpc.js.

importScripts('taxonomy.js', 'classify.js', 'rpc.js')

const BADGE_OK = '#10b981'
const BADGE_ERR = '#ef4444'
const BADGE_BUSY = '#f59e0b'
const CAPTURE_MAX = 32
const CAPTURE_TTL_MS = 60 * 60 * 1000
const HEADER_TTL_MS = 60_000
const PERSIST_DEBOUNCE_MS = 800

function setBadge(tabId, text, color) {
    if (tabId == null || tabId < 0) return
    chrome.action.setBadgeText({ text, tabId }).catch(() => {})
    if (color) chrome.action.setBadgeBackgroundColor({ color, tabId }).catch(() => {})
}

async function updateBadge(tabId) {
    if (tabId <= 0) return
    const count = (captured.get(tabId) ?? []).length
    setBadge(tabId, count > 0 ? String(count) : '', count > 0 ? BADGE_OK : undefined)
}

function flashBadge(tabId, text, color, delay = 2000) {
    setBadge(tabId, text, color)
    setTimeout(() => updateBadge(tabId).catch(() => {}), delay)
}

// ---- Header correlation ----
const pendingReq = new Map()
const headersByUrl = new Map()

function evictStaleHeaders(map) {
    const now = Date.now()
    for (const [key, entry] of map) {
        if (now - entry.at > HEADER_TTL_MS) map.delete(key)
    }
}

function noteReqHeaders(id, headers) {
    if (pendingReq.size > 500) evictStaleHeaders(pendingReq)
    pendingReq.set(id, { headers, at: Date.now() })
}

function noteUrlHeaders(url, headers) {
    if (!headers.length) return
    if (headersByUrl.size > 500) evictStaleHeaders(headersByUrl)
    headersByUrl.set(url, { headers, at: Date.now() })
}

function findUrlHeaders(...urls) {
    for (const u of urls) {
        if (!u) continue
        const entry = headersByUrl.get(u)
        if (!entry) continue
        if (Date.now() - entry.at > HEADER_TTL_MS) {
            headersByUrl.delete(u)
            continue
        }
        return entry.headers
    }
    return []
}

function takeReqHeaders(id) {
    const entry = pendingReq.get(id)
    pendingReq.delete(id)
    if (!entry || Date.now() - entry.at > HEADER_TTL_MS) return []
    return entry.headers
}

// ---- Per-tab capture store ----
const captured = new Map()
let hydrated = null
let persistTimer = null

async function hydrate() {
    if (hydrated) return hydrated
    hydrated = chrome.storage.session
        .get('mediaCapture')
        .then((res) => {
            for (const [tabId, list] of Object.entries(res.mediaCapture ?? {})) {
                captured.set(Number(tabId), list)
            }
        })
        .catch(() => {
            hydrated = null
        })
    return hydrated
}

function queuePersist() {
    if (persistTimer) return
    persistTimer = setTimeout(() => {
        persistTimer = null
        const out = {}
        for (const [tabId, list] of captured) {
            if (list.length) out[tabId] = list
        }
        chrome.storage.session.set({ mediaCapture: out }).catch(() => {})
    }, PERSIST_DEBOUNCE_MS)
}

function pruneCaptured(tabId, now = Date.now()) {
    const list = captured.get(tabId) ?? []
    const fresh = list.filter((m) => now - (m.at || 0) <= CAPTURE_TTL_MS)
    if (fresh.length !== list.length) {
        captured.set(tabId, fresh)
        queuePersist()
        updateBadge(tabId).catch(() => {})
    }
    return fresh
}

async function rememberMedia(tabId, url, headers, mime) {
    await hydrate()
    if (!tabId || tabId < 0) return
    const parts = urlParts(url)
    const match = mediaKindOf(url, mime, parts)
    if (!match || isSegment(url, parts)) return

    const list = captured.get(tabId) ?? []
    const existing = list.find((m) => m.url === url)
    if (existing) {
        existing.at = Date.now()
        if (headers.length) existing.headers = headers
        if (match.kind) existing.kind = match.kind
        if (match.protocol) existing.protocol = match.protocol
        if (match.streamRole) existing.streamRole = match.streamRole
        if (match.label) existing.label = match.label
        if (!existing.height) existing.height = heightFromUrl(url)
        if (mime && !existing.mime) existing.mime = mime
    } else {
        list.push({
            url,
            headers,
            at: Date.now(),
            manifest: match.manifest,
            kind: match.kind,
            protocol: match.protocol,
            streamRole: match.streamRole,
            label: match.label,
            mime: mime || '',
            height: heightFromUrl(url),
        })
    }
    captured.set(tabId, list.slice(-CAPTURE_MAX))
    queuePersist()
    updateBadge(tabId).catch(() => {})
}

async function scopeCaptured(tabId, urls) {
    await hydrate()
    const scopes = new Set(
        urls
            .filter((u) => typeof u === 'string' && /^https?:\/\//i.test(u))
            .map(urlScope)
            .filter(Boolean),
    )
    if (tabId == null || !scopes.size) return
    const live = pruneCaptured(tabId)
    const kept = live.filter((m) => scopes.has(urlScope(m.url)))
    if (kept.length !== live.length) {
        captured.set(tabId, kept)
        queuePersist()
        updateBadge(tabId).catch(() => {})
    }
}

async function captureContexts(tabId) {
    await hydrate()
    const list = pruneCaptured(tabId)
    const manifests = list
        .filter((m) => m.manifest)
        .sort(
            (a, b) =>
                manifestTier(b.url) - manifestTier(a.url) ||
                (b.height || 0) - (a.height || 0) ||
                b.at - a.at,
        )
    const files = list
        .filter((m) => !m.manifest)
        .sort((a, b) => (b.height || 0) - (a.height || 0) || b.at - a.at)
    return [...manifests, ...files].map((m) => ({
        url: m.url,
        headers: m.headers,
        kind: m.kind,
        protocol: m.protocol,
        streamRole: m.streamRole,
        label: m.label,
        mime: m.mime || '',
        ...(m.height ? { height: m.height } : {}),
    }))
}

function mergeSources(contexts, sources) {
    const dom = new Set((sources || []).map((s) => s?.url).filter(Boolean))
    // Keep only DOM-referenced audio so site UI sounds never hijack page pushes.
    const audioOnly = (c) =>
        !dom.has(c.url) && (/^audio\//i.test(c.mime || '') || AUDIO_EXT.has(urlParts(c.url).ext))
    const merged = contexts.filter((c) => !audioOnly(c))
    for (const source of sources || []) {
        const url = source?.url || ''
        if (!/^https?:\/\//i.test(url)) continue
        const mime = source.mime || ''
        const match = mediaKindOf(url, mime)
        const height =
            clampHeight(source.height) || heightFromLabel(source.label) || heightFromUrl(url)
        const width = clampWidth(source.width)
        const codecs = codecsFromMime(mime)
        const existing = merged.find((ctx) => ctx.url === url)
        if (existing) {
            if (!existing.height && height) existing.height = height
            if (!existing.width && width) existing.width = width
            if (!existing.codecs && codecs) existing.codecs = codecs
            if (!existing.label && source.label) existing.label = source.label
            if (!existing.mime && mime) existing.mime = mime
            if (!existing.kind && match?.kind) existing.kind = match.kind
            if (!existing.protocol && match?.protocol) existing.protocol = match.protocol
            if (!existing.streamRole && match?.streamRole) existing.streamRole = match.streamRole
            continue
        }
        merged.push({
            url,
            headers: findUrlHeaders(url),
            kind: match?.kind,
            protocol: match?.protocol,
            streamRole: match?.streamRole,
            label: source.label || match?.label,
            mime,
            ...(height ? { height } : {}),
            ...(width ? { width } : {}),
            ...(codecs ? { codecs } : {}),
        })
    }
    return merged
}

async function queryTab(tabId, message, fallback) {
    if (tabId == null) return fallback
    try {
        const res = await chrome.tabs.sendMessage(tabId, message)
        return res ?? fallback
    } catch {
        return fallback
    }
}

async function domSources(tabId, primary = false) {
    const res = await queryTab(tabId, { type: 'downloadanything-dom-sources', primary }, [])
    return Array.isArray(res) ? res : []
}

async function domTitle(tabId, fallback = '') {
    const res = await queryTab(tabId, { type: 'downloadanything-dom-title' }, '')
    return (typeof res === 'string' ? res.trim() : '') || fallback
}

async function domThumbnail(tabId, fallback = '') {
    const res = await queryTab(tabId, { type: 'downloadanything-dom-thumbnail' }, '')
    return (typeof res === 'string' ? res.trim() : '') || fallback
}

// ---- WebRequest & tab listeners ----
chrome.webRequest.onSendHeaders.addListener(
    (details) => {
        const headers = filterHeaders(details.requestHeaders ?? [])
        noteReqHeaders(details.requestId, headers)
        noteUrlHeaders(details.url, headers)
        rememberMedia(details.tabId, details.url, headers, '').catch(() => {})
    },
    { urls: ['http://*/*', 'https://*/*'] },
    ['requestHeaders', 'extraHeaders'],
)

chrome.webRequest.onResponseStarted.addListener(
    (details) => {
        rememberMedia(
            details.tabId,
            details.url,
            takeReqHeaders(details.requestId),
            mimeOf(details.responseHeaders ?? []),
        ).catch(() => {})
    },
    { urls: ['http://*/*', 'https://*/*'] },
    ['responseHeaders'],
)

chrome.webRequest.onErrorOccurred.addListener((details) => takeReqHeaders(details.requestId), {
    urls: ['http://*/*', 'https://*/*'],
})

chrome.tabs.onRemoved.addListener((tabId) => {
    captured.delete(tabId)
    queuePersist()
})

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
    if (!changeInfo.url) return
    captured.delete(tabId)
    queuePersist()
    updateBadge(tabId).catch(() => {})
})

// ---- Download interception ----
chrome.downloads.onDeterminingFilename.addListener((item, suggest) => {
    handleIntercept(item, suggest).catch(() => {})
    return true
})

async function handleIntercept(item, suggest) {
    const name = baseName(item.filename)
    let cancelled = false
    let suggested = false
    const finish = () => {
        if (suggested) return
        suggested = true
        try {
            suggest()
        } catch {}
    }
    try {
        if (!(await getConfig()).apiToken) return
        if (item.byExtensionId) return
        const url = item.finalUrl || item.url || ''
        if (!/^https?:\/\//i.test(url)) return
        try {
            await chrome.downloads.cancel(item.id)
            await chrome.downloads.erase({ id: item.id })
            cancelled = true
        } catch {
            return
        }
        const headers = findUrlHeaders(item.finalUrl, item.url)
        await rpc('push', {
            url,
            referer: item.referrer || '',
            title: name || 'download',
            contexts: headers.length ? [{ url, headers }] : [],
            download: {
                id: item.id,
                url: item.url,
                finalUrl: item.finalUrl,
                referrer: item.referrer,
                name,
                ext: extOf(name),
                mime: item.mime,
                fileSize: item.fileSize,
                totalBytes: item.totalBytes,
                startTime: item.startTime,
                danger: item.danger,
                incognito: item.incognito,
            },
        })
    } catch {
        if (cancelled) {
            chrome.downloads
                .download({ url: item.url, filename: name || undefined })
                .catch(() => {})
        }
    } finally {
        finish()
    }
}

// ---- Context menus & toolbar action ----
function updateContextMenus() {
    chrome.contextMenus.removeAll(() => {
        chrome.contextMenus.create({
            id: 'downloadanything-download-page',
            title: 'Send page to DownloadAnything',
            contexts: ['page'],
        })
        chrome.contextMenus.create({
            id: 'downloadanything-download-link',
            title: 'Download link with DownloadAnything',
            contexts: ['link'],
        })
        chrome.contextMenus.create({
            id: 'downloadanything-download-media',
            title: 'Download media with DownloadAnything',
            contexts: ['video', 'audio', 'image'],
        })
    })
}

chrome.runtime.onInstalled.addListener(updateContextMenus)

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
    const tabId = tab?.id
    const pageUrl = tab?.url || info.pageUrl || ''
    const title = tabId != null ? await domTitle(tabId, tab?.title) : tab?.title || ''
    const thumbnail = tabId != null ? await domThumbnail(tabId) : ''

    let targetUrl = pageUrl
    if (info.menuItemId === 'downloadanything-download-link' && info.linkUrl) {
        targetUrl = info.linkUrl
    } else if (
        info.menuItemId === 'downloadanything-download-media' &&
        (info.srcUrl || info.linkUrl)
    ) {
        targetUrl = info.srcUrl || info.linkUrl
        await scopeCaptured(tabId, [targetUrl])
    }
    const contexts =
        tabId != null ? mergeSources(await captureContexts(tabId), await domSources(tabId)) : []
    try {
        await rpc('push', {
            url: targetUrl,
            referer: pageUrl,
            title,
            thumbnail,
            contexts: contexts.slice(0, 16),
        })
        flashBadge(tabId, '✓', BADGE_OK)
    } catch {
        flashBadge(tabId, '!', BADGE_ERR, 3000)
    }
})

chrome.action.onClicked.addListener(async (tab) => {
    const config = await getConfig()
    if (!config.apiToken) {
        chrome.runtime.openOptionsPage()
        return
    }
    const tabId = tab?.id
    const pageUrl = tab?.url || ''
    if (!/^https?:\/\//i.test(pageUrl)) {
        chrome.runtime.openOptionsPage()
        return
    }
    const title = tabId != null ? await domTitle(tabId, tab?.title) : tab?.title || ''
    const thumbnail = tabId != null ? await domThumbnail(tabId) : ''
    const sources = tabId != null ? await domSources(tabId, true) : []
    if (tabId != null) {
        await scopeCaptured(
            tabId,
            sources.map((s) => s.url),
        )
    }
    const contexts = tabId != null ? mergeSources(await captureContexts(tabId), sources) : []
    setBadge(tabId, '…', BADGE_BUSY)
    try {
        await rpc('push', {
            url: pageUrl,
            referer: pageUrl,
            title,
            thumbnail,
            contexts: contexts.slice(0, 16),
        })
        flashBadge(tabId, '✓', BADGE_OK)
    } catch (err) {
        if (
            String(err?.message || err)
                .toLowerCase()
                .includes('token')
        ) {
            chrome.runtime.openOptionsPage()
        }
        flashBadge(tabId, '!', BADGE_ERR, 3000)
    }
})

// ---- Content-script & options message dispatcher ----
async function handlePush({ pageUrl, mediaUrl, referer, title, thumbnail, sources }, sender) {
    const tabId = sender?.tab?.id
    const tabUrl = sender?.tab?.url || ''
    const subframe = sender?.frameId != null && sender.frameId !== 0
    const targetReferer = subframe && tabUrl ? tabUrl : referer || tabUrl || pageUrl
    const resolvedTitle =
        (tabId != null ? await domTitle(tabId) : '') || title || sender?.tab?.title || ''
    const resolvedThumbnail = thumbnail || (tabId != null ? await domThumbnail(tabId) : '') || ''
    await scopeCaptured(tabId, [mediaUrl, ...(sources || []).map((s) => s?.url)])
    const contexts = mergeSources(tabId != null ? await captureContexts(tabId) : [], sources)
    if (
        mediaUrl &&
        /^https?:\/\//i.test(mediaUrl) &&
        !contexts.some((ctx) => ctx.url === mediaUrl)
    ) {
        contexts.unshift({ url: mediaUrl, headers: findUrlHeaders(mediaUrl) })
    }
    try {
        const res = await rpc('push', {
            url: pageUrl,
            referer: targetReferer,
            title: resolvedTitle,
            thumbnail: resolvedThumbnail,
            contexts: contexts.slice(0, 16),
        })
        flashBadge(tabId, '✓', BADGE_OK)
        return res
    } catch (err) {
        flashBadge(tabId, '!', BADGE_ERR)
        throw err
    }
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    const run = (promise) =>
        promise
            .then((data) => sendResponse({ ok: true, data }))
            .catch((err) => sendResponse({ ok: false, error: String(err.message || err) }))
    switch (msg?.type) {
        case 'push':
            run(handlePush(msg, sender))
            return true
        case 'testConnection':
            run(
                (async () => {
                    const start = Date.now()
                    const res = await rpc('ping')
                    return { ...res, latencyMs: Date.now() - start }
                })(),
            )
            return true
        default:
            return false
    }
})
