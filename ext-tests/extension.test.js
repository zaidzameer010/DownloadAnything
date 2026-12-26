import { afterEach, beforeEach, expect, jest, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { createContext, runInContext } from 'node:vm'

const immediate = setImmediate
const flush = () => new Promise((resolve) => immediate(resolve))

beforeEach(() => jest.useFakeTimers())
afterEach(() => {
    jest.clearAllTimers()
    jest.useRealTimers()
})

function background(captures = {}, respond, config = { apiPort: 16801, apiToken: 'test-token' }) {
    const event = () => {
        const listeners = []
        return {
            addListener(listener) {
                listeners.push(listener)
            },
            emit(...args) {
                for (const listener of listeners) listener(...args)
            },
        }
    }
    const sockets = []
    class Socket {
        static OPEN = 1
        readyState = 0
        frames = []
        constructor() {
            sockets.push(this)
        }
        close() {
            this.readyState = 3
        }
        send(frame) {
            this.frames.push(JSON.parse(frame))
            if (!respond) return
            const { id, method, params } = JSON.parse(frame)
            this.onmessage({ data: JSON.stringify({ id, result: respond(method, params) }) })
        }
        open() {
            this.readyState = 1
            this.onopen()
        }
    }
    const downloadCalls = []
    const context = createContext({
        URL,
        Date,
        console,
        WebSocket: Socket,
        setTimeout,
        clearTimeout,
        chrome: {
            action: {
                onClicked: event(),
                setBadgeText: async () => {},
                setBadgeBackgroundColor: async () => {},
            },
            storage: {
                local: { get: async () => config },
                session: { get: async () => ({ mediaCapture: captures }), set: async () => {} },
                onChanged: event(),
            },
            webRequest: {
                onSendHeaders: event(),
                onResponseStarted: event(),
                onErrorOccurred: event(),
            },
            tabs: { onRemoved: event(), onUpdated: event() },
            downloads: {
                onDeterminingFilename: event(),
                onChanged: event(),
                pause: async (id) => downloadCalls.push(['pause', id]),
                resume: async (id) => downloadCalls.push(['resume', id]),
                cancel: async (id) => downloadCalls.push(['cancel', id]),
                erase: async ({ id }) => downloadCalls.push(['erase', id]),
                download: async (opts) => downloadCalls.push(['download', opts.url]),
                setUiOptions: async () => {},
            },
            contextMenus: { onClicked: event() },
            runtime: { onInstalled: event(), onMessage: event() },
        },
    })
    context.importScripts = (...names) => {
        for (const name of names) {
            runInContext(readFileSync(new URL(`../ext/${name}`, import.meta.url), 'utf8'), context)
        }
    }
    runInContext(readFileSync(new URL('../ext/background.js', import.meta.url), 'utf8'), context)
    return { context, sockets, downloadCalls }
}

test('manifest capture classification uses stream kind plus protocol and role', () => {
    const { context } = background()
    expect(context.mediaKindOf('https://cdn.example/master.m3u8', '')).toMatchObject({
        kind: 'stream',
        protocol: 'hls',
        streamRole: 'master',
        manifest: true,
    })
    expect(context.mediaKindOf('https://cdn.example/index-v1-a1.m3u8', '')).toMatchObject({
        kind: 'stream',
        protocol: 'hls',
        streamRole: 'variant',
        manifest: true,
    })
    expect(
        context.mediaKindOf('https://cdn.example/manifest', 'application/dash+xml'),
    ).toMatchObject({
        kind: 'stream',
        protocol: 'dash',
        streamRole: 'master',
        manifest: true,
    })
})

test('configuration changes close an in-progress extension connection', async () => {
    const { context, sockets } = background()
    const connecting = context.getConnectedSocket()
    await flush()
    expect(sockets).toHaveLength(1)
    context.chrome.storage.onChanged.emit({ apiPort: { newValue: 16802 } }, 'local')
    expect(sockets[0].readyState).toBe(3)
    sockets[0].onclose({ code: 1000 })
    await expect(connecting).rejects.toThrow()
})

test('intercept cancels and erases Chrome copy, then pushes the item', async () => {
    const { context, sockets, downloadCalls } = background({}, () => ({ ok: true }))
    const item = {
        id: 7,
        filename: '/tmp/f.iso',
        url: 'https://cdn.example/f.iso',
        finalUrl: 'https://cdn.example/f.iso',
        referrer: '',
        mime: 'application/octet-stream',
    }
    let suggested = 0
    const pushed = context.handleIntercept(item, () => {
        suggested += 1
    })
    await flush()
    sockets[0].open()
    await pushed
    // Chrome's copy is gone up front — the modal never waits on a verdict.
    expect(downloadCalls).toEqual([
        ['cancel', 7],
        ['erase', 7],
    ])
    expect(suggested).toBe(1)
    const frame = sockets[0].frames.find((f) => f.method === 'push')
    expect(frame.params.download).toEqual({
        id: 7,
        url: 'https://cdn.example/f.iso',
        finalUrl: 'https://cdn.example/f.iso',
        referrer: '',
        name: 'f.iso',
        ext: 'iso',
        mime: 'application/octet-stream',
    })
})

test('an unpaired extension leaves Chrome downloads untouched', async () => {
    const { context, downloadCalls } = background({}, () => ({ ok: true }), {
        apiPort: 16801,
        apiToken: '',
    })
    let suggested = 0
    await context.handleIntercept(
        { id: 10, url: 'https://cdn.example/i.bin', filename: '/tmp/i.bin' },
        () => {
            suggested += 1
        },
    )
    expect(downloadCalls).toEqual([])
    expect(suggested).toBe(1)
})

test('a download Chrome cannot cancel is left alone', async () => {
    const { context, sockets, downloadCalls } = background({}, () => ({ ok: true }))
    // Chrome refused to cancel the item (already finished/gone).
    context.chrome.downloads.cancel = async () => {
        throw new Error('gone')
    }
    let suggested = 0
    await context.handleIntercept(
        { id: 11, url: 'https://cdn.example/j.iso', filename: '/tmp/j.iso' },
        () => {
            suggested += 1
        },
    )
    // No takeover, no push, no restore attempt — the item is untouched.
    expect(sockets).toHaveLength(0)
    expect(downloadCalls).toEqual([])
    expect(suggested).toBe(1)
})

test('an old extension socket cannot reject requests on its replacement', async () => {
    const { context, sockets } = background()
    const old = context.getConnectedSocket()
    await flush()
    sockets[0].open()
    await old
    context.closeActiveSocket('config changed')
    const next = context.getConnectedSocket()
    await flush()
    sockets[1].open()
    await next
    const request = context.rpc('ping')
    await flush()
    sockets[0].onclose({ code: 1000 })
    sockets[1].onmessage({ data: JSON.stringify({ id: 1, result: { ok: true } }) })
    expect(await request).toEqual({ ok: true })
    expect(await context.getConnectedSocket()).toBe(sockets[1])
})

test('selected-player scoping runs after persisted captures hydrate', async () => {
    const { context } = background({
        4: [
            { url: 'https://cdn.example/a/video.mp4', at: Date.now() },
            { url: 'https://cdn.example/b/video.mp4', at: Date.now() },
        ],
    })
    await context.scopeCaptured(4, ['https://cdn.example/b/video.mp4'])
    const captures = await context.captureContexts(4)
    expect(captures.map((c) => c.url)).toEqual(['https://cdn.example/b/video.mp4'])
})

test('empty media sources do not become the page URL', () => {
    let listener
    const window = { addEventListener() {} }
    window.top = window
    const document = {
        nodeType: 9,
        documentElement: {},
        querySelectorAll: () => [],
        addEventListener() {},
    }
    const context = createContext({
        URL,
        window,
        document,
        location: { href: 'https://page.example/watch' },
        MutationObserver: class {
            observe() {}
        },
        chrome: {
            runtime: {
                onMessage: {
                    addListener(fn) {
                        listener = fn
                    },
                },
            },
        },
    })
    runInContext(readFileSync(new URL('../ext/content.js', import.meta.url), 'utf8'), context)
    const element = { currentSrc: '', getAttribute: () => null, querySelectorAll: () => [] }
    document.querySelectorAll = () => [element]
    let sources
    listener({ type: 'downloadanything-dom-sources' }, {}, (value) => {
        sources = value
    })
    expect(sources).toEqual([])
})

test('primary DOM source picks the largest visible player', () => {
    let listener
    const window = { addEventListener() {} }
    window.top = window
    const document = {
        nodeType: 9,
        documentElement: {},
        querySelectorAll: () => [],
        addEventListener() {},
    }
    const context = createContext({
        URL,
        window,
        document,
        location: { href: 'https://page.example/watch' },
        MutationObserver: class {
            observe() {}
        },
        chrome: {
            runtime: {
                onMessage: {
                    addListener(fn) {
                        listener = fn
                    },
                },
            },
        },
    })
    runInContext(readFileSync(new URL('../ext/content.js', import.meta.url), 'utf8'), context)
    const main = {
        currentSrc: 'https://cdn.example/main.m3u8',
        getAttribute: () => null,
        querySelectorAll: () => [],
        getBoundingClientRect: () => ({ width: 1280, height: 720 }),
    }
    const rec = {
        currentSrc: 'https://cdn.example/rec.m3u8',
        getAttribute: () => null,
        querySelectorAll: () => [],
        getBoundingClientRect: () => ({ width: 320, height: 180 }),
    }
    document.querySelectorAll = () => [rec, main]
    let sources
    listener({ type: 'downloadanything-dom-sources', primary: true }, {}, (value) => {
        sources = value
    })
    expect(sources.map((source) => source.url)).toEqual(['https://cdn.example/main.m3u8'])
})

test('primary player poster beats a recommendation thumbnail', () => {
    let listener
    const main = {
        currentSrc: '',
        getAttribute: (name) => (name === 'poster' ? 'https://cdn.example/main.jpg' : null),
        querySelectorAll: () => [],
        getBoundingClientRect: () => ({ width: 1280, height: 720 }),
        parentElement: null,
    }
    const rec = {
        className: 'thumb',
        id: '',
        alt: '',
        currentSrc: 'https://cdn.example/rec.jpg',
        getAttribute: () => null,
    }
    const recRoot = {
        className: 'thumb',
        getAttribute: (name) => (name === 'data-thumb' ? 'https://cdn.example/rec.jpg' : null),
        querySelectorAll: () => [],
        getBoundingClientRect: () => ({ width: 320, height: 180 }),
    }
    const window = { addEventListener() {} }
    window.top = window
    const document = {
        nodeType: 9,
        documentElement: {},
        addEventListener() {},
        querySelectorAll: () => [],
        querySelector: () => null,
    }
    const context = createContext({
        URL,
        window,
        document,
        location: { href: 'https://page.example/watch' },
        MutationObserver: class {
            observe() {}
        },
        getComputedStyle: () => ({ backgroundImage: '' }),
        chrome: {
            runtime: {
                onMessage: {
                    addListener(fn) {
                        listener = fn
                    },
                },
            },
        },
    })
    runInContext(readFileSync(new URL('../ext/content.js', import.meta.url), 'utf8'), context)
    document.querySelectorAll = (selector) => {
        if (selector === 'video, audio') return [main]
        if (selector === 'img') return [rec]
        if (selector.startsWith('video, [')) return [recRoot]
        return []
    }
    let thumbnail
    listener({ type: 'downloadanything-dom-thumbnail' }, {}, (value) => {
        thumbnail = value
    })
    expect(thumbnail).toBe('https://cdn.example/main.jpg')
})

test('primary player scoping drops recommendation captures', async () => {
    const main = 'https://video.example/key=a/media=1080p/main.m3u8'
    const rec = 'https://video.example/key=b/media=360p/rec.m3u8'
    const { context } = background({
        4: [
            { url: main, at: Date.now() },
            { url: rec, at: Date.now() },
        ],
    })
    await context.scopeCaptured(4, [main])
    const captures = await context.captureContexts(4)
    expect(captures.map((c) => c.url)).toEqual([main])
})

test.each(['offline', 'no-ui'])(
    'a cancelled download is re-issued in Chrome when the app is %s',
    async (state) => {
        const events = []
        const { context, sockets, downloadCalls } = background({}, (method) => {
            if (state === 'offline') throw new Error('unavailable')
            if (method === 'push') throw new Error('no ui')
            return { acceptsPush: true }
        })
        const connecting = context.getConnectedSocket()
        await flush()
        sockets[0].open()
        if (state !== 'offline') await connecting
        else await connecting.catch(() => {})
        context.chrome.downloads.download = async () => {
            events.push('restore')
        }
        await context.handleIntercept(
            { id: 1, url: 'https://files.example/file.bin', filename: '/dl/file.bin' },
            () => events.push('suggest'),
        )
        expect(downloadCalls).toEqual([
            ['cancel', 1],
            ['erase', 1],
        ])
        expect(events).toEqual(['restore', 'suggest'])
    },
)

test('Chrome takeover cancels, erases, pushes, then resolves the deferred filename', async () => {
    const events = []
    let payload
    const { context, sockets, downloadCalls } = background({}, (method, params) => {
        events.push(method)
        if (method === 'push') payload = params
        return { acceptsPush: true }
    })
    const connecting = context.getConnectedSocket()
    await flush()
    sockets[0].open()
    await connecting
    await context.handleIntercept(
        {
            id: 1,
            url: 'https://files.example/file.bin',
            filename: '/downloads/file.bin',
            mime: 'application/octet-stream',
            totalBytes: 100,
            bytesReceived: 50,
            paused: false,
            canResume: true,
            state: 'in_progress',
            exists: true,
        },
        () => events.push('suggest'),
    )
    expect(events).toEqual(['push', 'suggest'])
    expect(downloadCalls).toEqual([
        ['cancel', 1],
        ['erase', 1],
    ])
    expect(payload.download).toEqual({
        id: 1,
        url: 'https://files.example/file.bin',
        name: 'file.bin',
        ext: 'bin',
        mime: 'application/octet-stream',
        totalBytes: 100,
    })
})

test('extension-initiated downloads are released untouched', async () => {
    const { context } = background()
    const events = []
    context.chrome.downloads.cancel = async () => {
        events.push('cancel')
    }
    await context.handleIntercept(
        { id: 1, url: 'https://files.example/file.bin', byExtensionId: 'self' },
        () => events.push('suggest'),
    )
    expect(events).toEqual(['suggest'])
})

test.each([
    ['123.mp4', false],
    ['123.mp3', false],
    ['chunky.mp4', false],
    ['segment1.webm', false],
    ['initial.mov', false],
    ['part1.mp4', false],
    ['movie.ts', false],
    ['123.ts', true],
    ['12-34_5.ts', true],
    ['part1.ts', true],
    ['range1.m4s', true],
    ['chunk1.ts', true],
    ['init.mp4', true],
    ['init.m4s', true],
    ['init.m3u8', false],
    ['init-v1-a1.mp4', true],
    ['init_0.m4s', true],
    ['init2.m4s', true],
    ['123.mpd', false],
])('segment detection keeps standalone media: %s', (name, segment) => {
    const { context } = background()
    expect(context.isSegment(`https://cdn.example/${name}`)).toBe(segment)
})

test('URL height detection matches Python ladder tokens', () => {
    const { context } = background()
    expect(context.heightFromUrl('https://cdn.example/720p/index.m3u8')).toBe(720)
    expect(context.heightFromUrl('https://cdn.example/index_1280x720.m3u8')).toBe(720)
    expect(context.heightFromUrl('https://cdn.example/v.mp4?res=1080p')).toBe(1080)
    expect(context.heightFromUrl('https://cdn.example/1337p/v.mp4')).toBe(0)
    expect(context.heightFromUrl('https://cdn.example/480p/v.mp4')).toBe(480)
})

test('valid numbered and prefix-named files survive capture, transport parts do not', async () => {
    const { context } = background()
    for (const name of ['123.mp4', 'chunky.mp4', 'part1.mp4', '123.ts', '12-34.ts', 'init.mp4']) {
        await context.rememberMedia(4, `https://cdn.example/${name}`, [], 'video/mp4')
    }
    expect((await context.captureContexts(4)).map((entry) => entry.url).sort()).toEqual([
        'https://cdn.example/123.mp4',
        'https://cdn.example/chunky.mp4',
        'https://cdn.example/part1.mp4',
    ])
})

test('connection timeout closes the socket and clears the connecting state', async () => {
    const { context, sockets } = background()
    const connecting = context.getConnectedSocket()
    const failed = connecting.catch((error) => error)
    await flush()
    jest.advanceTimersByTime(10_000)
    expect((await failed).message).toContain('Connection timed out')
    expect(sockets[0].readyState).toBe(3)
    const reconnecting = context.getConnectedSocket()
    await flush()
    expect(sockets).toHaveLength(2)
    sockets[1].open()
    expect(await reconnecting).toBe(sockets[1])
})

test('RPC timeout clears pending requests', async () => {
    const { context, sockets } = background()
    const request = context.rpc('ping')
    const failed = request.catch((error) => error)
    await flush()
    sockets[0].open()
    await flush()
    jest.advanceTimersByTime(30_000)
    expect((await failed).message).toContain('RPC timeout')
    expect(sockets[0].readyState).toBe(3)
    const recovered = context.rpc('ping')
    await flush()
    expect(sockets).toHaveLength(2)
    sockets[1].open()
    await flush()
    const { id } = sockets[1].frames.at(-1)
    sockets[1].onmessage({ data: JSON.stringify({ id, result: { ok: true } }) })
    expect(await recovered).toEqual({ ok: true })
})

test.each(['idle', 'config changed'])('%s closure closes the socket', async (reason) => {
    const { context, sockets } = background()
    const connecting = context.getConnectedSocket()
    await flush()
    sockets[0].open()
    await connecting
    if (reason === 'idle') jest.advanceTimersByTime(12_000)
    else context.closeActiveSocket(reason)
    sockets[0].onclose({ code: 1000 })
    expect(sockets[0].readyState).toBe(3)
})

test('capture persistence coalesces updates until the debounce fires', async () => {
    const { context } = background()
    const writes = []
    context.chrome.storage.session.set = async (value) => {
        writes.push(value)
    }
    await context.rememberMedia(4, 'https://cdn.example/a.mp4', [], '')
    await context.rememberMedia(4, 'https://cdn.example/b.mp4', [], '')
    jest.advanceTimersByTime(799)
    expect(writes).toHaveLength(0)
    jest.advanceTimersByTime(1)
    expect(writes).toHaveLength(1)
    expect(writes[0].mediaCapture[4]).toHaveLength(2)
})

test('badge flash restores the capture count when its timer fires', async () => {
    const { context } = background()
    await context.rememberMedia(4, 'https://cdn.example/a.mp4', [], '')
    const badges = []
    context.chrome.action.setBadgeText = async ({ text }) => {
        badges.push(text)
    }
    context.flashBadge(4, 'OK', '#10b981')
    jest.advanceTimersByTime(2000)
    expect(badges).toEqual(['OK', '1'])
})
