import { expect, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { createContext, runInContext } from 'node:vm'

const flush = () => new Promise((resolve) => setImmediate(resolve))

function transport(invoke) {
    const sockets = []
    class Socket {
        static OPEN = 1
        readyState = 0
        sent = []
        constructor(url) {
            this.url = url
            sockets.push(this)
        }
        close() {
            this.readyState = 3
        }
        send(frame) {
            this.sent.push(JSON.parse(frame))
        }
        open() {
            this.readyState = 1
            this.onopen()
        }
        reply(result) {
            this.onmessage({ data: JSON.stringify({ id: this.sent.at(-1).id, result }) })
        }
    }
    const context = createContext({
        URLSearchParams,
        console,
        WebSocket: Socket,
        window: invoke ? { __TAURI__: { core: { invoke } } } : {},
        location: { search: '', host: 'localhost:5173', protocol: 'http:', pathname: '/' },
        localStorage: { getItem: () => 'test-token', setItem() {} },
        history: { replaceState() {} },
        setTimeout: () => 1,
        clearTimeout() {},
    })
    const source = new Bun.Transpiler({ loader: 'ts' })
        .transformSync(readFileSync(new URL('../ui/src/tauri.ts', import.meta.url), 'utf8'))
        .replace(/^export /gm, '')
    runInContext(`${source}\nglobalThis.client = {getAppSettings};`, context)
    return { context, sockets, client: context.client }
}

test('Tauri credentials are retried while the backend is still starting', async () => {
    let calls = 0
    const { context } = transport(async () => ({
        port: 16801,
        token: ++calls === 1 ? '' : 'ready-token',
    }))
    await expect(context.ensureBackendInfo()).rejects.toThrow()
    await context.ensureBackendInfo()
    expect(calls).toBe(2)
})

test('closing an obsolete UI connection leaves the replacement RPC intact', async () => {
    const { sockets, client } = transport()
    const first = client.getAppSettings()
    await flush()
    sockets[0].onerror()
    await expect(first).rejects.toThrow()
    const second = client.getAppSettings()
    await flush()
    sockets[1].open()
    await flush()
    sockets[0].onclose({ code: 1006 })
    sockets[1].reply({ apiPort: 16801 })
    expect(await second).toEqual({ apiPort: 16801 })
})

test('failed UI sends do not leave pending RPC entries', async () => {
    const { sockets, client, context } = transport()
    const request = client.getAppSettings()
    await flush()
    sockets[0].send = () => {
        throw new Error('socket failed')
    }
    sockets[0].open()
    await expect(request).rejects.toThrow('socket failed')
    expect(runInContext('pending.size', context)).toBe(0)
})

test('UI transport ignores non-object JSON frames', async () => {
    const { sockets, client } = transport()
    const request = client.getAppSettings()
    await flush()
    sockets[0].open()
    await flush()
    expect(() => sockets[0].onmessage({ data: 'null' })).not.toThrow()
    sockets[0].reply({ apiPort: 16801 })
    await request
})
