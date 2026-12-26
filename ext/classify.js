// Pure URL, MIME, segment, and resolution classifiers for the extension worker.
// Consumes globalThis.DOWNLOADANYTHING_TAXONOMY (generated from schema/taxonomy.py).

const {
    VIDEO_EXTS,
    AUDIO_EXTS,
    HLS_EXTS,
    DASH_EXTS,
    RETIRED_EXTS,
    MASTER_STEMS,
    SEGMENT_STEMS_TRANSPORT,
    TRANSPORT_EXTS,
} = globalThis.DOWNLOADANYTHING_TAXONOMY

const HEADER_ALLOW = /^(?:cookie|referer|origin|user-agent|accept-language|x-)/
const MEDIA_EXT = new Set([...VIDEO_EXTS, ...AUDIO_EXTS])
const AUDIO_EXT = new Set(AUDIO_EXTS)
const HLS_EXT = new Set(HLS_EXTS)
const DASH_EXT = new Set(DASH_EXTS)
const RETIRED_EXT = new Set(RETIRED_EXTS)
const TRANSPORT_EXT = new Set(TRANSPORT_EXTS)
// Prefixes only disqualify transport containers so real `part1.mp4` stays capturable.
const SEGMENT_PREFIX_TS = new RegExp(`^(?:${SEGMENT_STEMS_TRANSPORT.join('|')})`)
const HEIGHT_STEPS = new Set([144, 240, 360, 480, 540, 576, 720, 1080, 1440, 2160, 4320])

const baseName = (path) => (path || '').split(/[\\/]/).pop() || ''

const extOf = (name) => {
    const i = (name || '').lastIndexOf('.')
    return i > 0 ? name.slice(i + 1).toLowerCase() : ''
}

function urlParts(url) {
    try {
        const u = new URL(url, 'http://localhost')
        const path = u.pathname
        const base = path.split('/').filter(Boolean).pop() || ''
        const dot = base.lastIndexOf('.')
        return {
            path,
            stem: (dot > 0 ? base.slice(0, dot) : base).toLowerCase(),
            ext: dot > 0 ? base.slice(dot + 1).toLowerCase() : '',
            query: u.search.toLowerCase().replace(/^\?/, ''),
        }
    } catch {
        return { path: '', stem: '', ext: '', query: '' }
    }
}

function isMasterPlaylist(stem, query) {
    return MASTER_STEMS.some((token) => stem.includes(token)) || /(?:^|&)multi=/.test(query)
}

function heightFromUrl(url) {
    let text
    try {
        const u = new URL(url, 'http://localhost')
        text = decodeURIComponent(`${u.pathname}?${u.search}`)
    } catch {
        return 0
    }
    const dims = /(?:^|[^0-9])(\d{3,4})x(\d{3,4})(?:[^0-9]|$)/i.exec(text)
    if (dims && HEIGHT_STEPS.has(Number(dims[2]))) return Number(dims[2])
    const res = /(?:^|[^0-9])(\d{3,4})p(?:[^0-9]|$)/i.exec(text)
    if (res && HEIGHT_STEPS.has(Number(res[1]))) return Number(res[1])
    return 0
}

function heightFromLabel(label) {
    const match = /^(\d{3,4})p/i.exec(label || '')
    const h = match ? Number(match[1]) : 0
    return HEIGHT_STEPS.has(h) ? h : 0
}

function clampHeight(value) {
    const h = Number(value) || 0
    return h >= 144 && h <= 4320 ? h : 0
}

function clampWidth(value) {
    const w = Number(value) || 0
    return w >= 16 && w <= 16384 ? w : 0
}

function codecsFromMime(mime) {
    const match = /codecs\s*=\s*"?([^";]+)/i.exec(mime || '')
    if (!match) return ''
    return match[1]
        .split(',')
        .map((codec) => codec.trim())
        .filter((codec) => codec && !/^(?:none|unknown)$/i.test(codec))
        .join(', ')
}

function filterHeaders(raw) {
    return raw
        .filter((h) => h.name && HEADER_ALLOW.test(h.name.toLowerCase()) && h.value)
        .map((h) => ({ name: h.name.toLowerCase(), value: h.value }))
}

function mediaKindOf(url, mime, parts = urlParts(url)) {
    const normMime = (mime || '').toLowerCase()
    const { stem, ext, query } = parts
    if (RETIRED_EXT.has(ext)) return null

    if (HLS_EXT.has(ext) || /mpegurl/i.test(normMime)) {
        const master = isMasterPlaylist(stem, query)
        return {
            kind: 'stream',
            protocol: 'hls',
            streamRole: master ? 'master' : 'variant',
            manifest: true,
            label: master ? 'HLS Master' : 'HLS Stream',
        }
    }
    if (DASH_EXT.has(ext) || /dash\+xml/i.test(normMime)) {
        return {
            kind: 'stream',
            protocol: 'dash',
            streamRole: 'master',
            manifest: true,
            label: 'DASH Manifest',
        }
    }
    if (/^(?:video|audio)\//i.test(normMime) && !normMime.includes('mp2t')) {
        return { kind: 'file', manifest: false, label: (ext || 'media').toUpperCase() }
    }
    if (MEDIA_EXT.has(ext)) {
        return { kind: 'file', manifest: false, label: ext.toUpperCase() }
    }
    return null
}

function isSegment(url, parts = urlParts(url)) {
    const { stem, ext } = parts
    if (!ext || HLS_EXT.has(ext) || DASH_EXT.has(ext)) return false
    if (
        stem === 'init' ||
        stem.startsWith('init-') ||
        stem.startsWith('init_') ||
        /^init\d+$/.test(stem)
    ) {
        return true
    }
    return TRANSPORT_EXT.has(ext) && (/^[\d_-]+$/.test(stem) || SEGMENT_PREFIX_TS.test(stem))
}

function mimeOf(rawHeaders) {
    try {
        return (rawHeaders.find((h) => h.name.toLowerCase() === 'content-type')?.value ?? '')
            .split(';')[0]
            .trim()
            .toLowerCase()
    } catch {
        return ''
    }
}

function manifestTier(url) {
    try {
        const stem = new URL(url).pathname.split('/').pop()?.toLowerCase() ?? ''
        return stem.includes('master') ? 2 : stem.includes('index') ? 1 : 0
    } catch {
        return 0
    }
}

function urlScope(url) {
    try {
        const u = new URL(url)
        return `${u.origin}${u.pathname.slice(0, u.pathname.lastIndexOf('/') + 1)}`
    } catch {
        return ''
    }
}
