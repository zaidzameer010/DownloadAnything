// DownloadAnything extension settings — token + port pairing with the desktop engine.

const $ = (id) => document.getElementById(id)

const { DEFAULT_API_PORT } = globalThis.DOWNLOADANYTHING_TAXONOMY

const statusBadge = $('status-badge')
const statusLabel = $('status-label')
const statusLine = $('status-line')
const tokenInput = $('token')
const portInput = $('port')
const btnSave = $('btn-save')
const btnToggleToken = $('btn-toggle-token')
const btnPasteToken = $('btn-paste-token')

$('version-tag').textContent = `v${chrome.runtime.getManifest().version}`

function setStatus(state, label, detail = '') {
    statusBadge.className = `status-badge${state ? ` ${state}` : ''}`
    statusLabel.textContent = label
    statusLine.textContent = detail
}

async function checkConnection() {
    setStatus('', 'Checking…', 'Handshaking…')
    try {
        const res = await chrome.runtime.sendMessage({ type: 'testConnection' })
        if (res?.ok) {
            const latency = res.data?.latencyMs != null ? `${res.data.latencyMs}ms` : ''
            const version = res.data?.engine?.version || 'yt-dlp'
            setStatus(
                'connected',
                'Connected',
                `${version} running${latency ? ` · ${latency}` : ''}`,
            )
        } else {
            const err = res?.error || 'Unreachable — is DownloadAnything running?'
            setStatus('error', err.toLowerCase().includes('token') ? 'Bad Token' : 'Offline', err)
        }
    } catch (e) {
        setStatus('error', 'Offline', String(e?.message || e))
    }
}

async function save() {
    const port = Math.trunc(Number(portInput.value)) || DEFAULT_API_PORT
    await chrome.storage.local.set({
        apiToken: tokenInput.value.trim(),
        apiPort: Math.min(65535, Math.max(1, port)),
    })

    btnSave.classList.add('saved')
    btnSave.textContent = 'Saved ✓'
    setTimeout(() => {
        btnSave.classList.remove('saved')
        btnSave.textContent = 'Save'
    }, 1500)

    checkConnection()
}

async function load() {
    const c = await chrome.storage.local.get({ apiToken: '', apiPort: DEFAULT_API_PORT })
    tokenInput.value = (c.apiToken || '').trim()
    portInput.value = Number(c.apiPort) || DEFAULT_API_PORT
    if (tokenInput.value) checkConnection()
    else setStatus('', 'No Token', 'Paste the token from DownloadAnything → Options → Engine')
}

btnToggleToken.addEventListener('click', (e) => {
    e.preventDefault()
    const show = tokenInput.type === 'password'
    tokenInput.type = show ? 'text' : 'password'
    btnToggleToken.textContent = show ? 'Hide' : 'Show'
})

btnPasteToken.addEventListener('click', async (e) => {
    e.preventDefault()
    try {
        const text = await navigator.clipboard.readText()
        if (text) tokenInput.value = text.trim()
    } catch {
        tokenInput.focus()
        tokenInput.select()
    }
})

btnSave.addEventListener('click', save)
document.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && (e.target === tokenInput || e.target === portInput)) save()
})

load()
