import { Gear, Pause, Play, Plus, TrashBin, Tray, TriangleExclamation } from '@gravity-ui/icons'
import {
    Button,
    CloseButton,
    ScrollShadow,
    SearchField,
    Spinner,
    Toast,
    toast,
} from '@heroui/react'
import { useEffect, useEffectEvent, useMemo, useRef, useState } from 'react'
import { LogoMark } from './components/brand'
import { ExtractDialog } from './components/extract-dialog'
import { InterceptModal } from './components/intercept'
import { type Job, ProbeModal } from './components/probe'
import { StatusAlert } from './components/status-alert'
import { TaskInfoDrawer } from './components/task-info'
import { StatusMark } from './components/task-status'
import { TorrentPickerDialog } from './components/torrent'
import { DownloadsView } from './downloads'
import { isFileUrl } from './filter'
import { errMsg, fmtBytesCompact } from './fmt'
import { IconBtn } from './icon-btn'
import { SettingsPage } from './settings'
import type { PendingTaskActions, TaskAction, TaskUiAction } from './status'
import { isDoneStatus } from './status'
import { TASK_FILTERS } from './task-filters'
import { taskName, tasksFor } from './tasks'
import {
    downloadControl,
    extractMedia,
    focusWindow,
    logError,
    onDownloads,
    onEngine,
    onPush,
    onTorrentFiles,
    onUpdateReady,
    type PushPayload,
    readTorrentFile,
    restartApp,
    setSpeedIndicator,
    takePendingTorrents,
} from './tauri'
import { isMagnet, isTorrentUrl } from './torrents'
import type {
    ChromeDownloadMeta,
    DownloadsSnapshot,
    EngineStatus,
    ExtractOptions,
    RequestContext,
} from './types'

let jobSeq = 0
const probingNow = new Set<string>()

type InterceptJob = {
    dl: ChromeDownloadMeta
    referer?: string
    contexts?: RequestContext[]
}

/** btoa chokes on a spread over ~64KB — chunk it. */
function bytesToB64(bytes: Uint8Array) {
    let bin = ''
    for (let i = 0; i < bytes.length; i += 0x8000) {
        bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000))
    }
    return btoa(bin)
}

export default function App() {
    const [page, setPage] = useState<'downloads' | 'settings'>('downloads')
    const [raw, setRaw] = useState('')
    const [jobs, setJobs] = useState<Job[]>([])
    const [busy, setBusy] = useState(false)
    const [snap, setSnap] = useState<DownloadsSnapshot | null>(null)
    const [engine, setEngine] = useState<EngineStatus | null>(null)
    const [pendingActions, setPendingActions] = useState<PendingTaskActions>({})
    const [selected, setSelected] = useState<Set<string>>(new Set())
    const selectionAnchor = useRef<string | null>(null)

    const pendingControls = useRef(new Map<string, TaskAction>())
    const [query, setQuery] = useState('')
    const [statusFilter, setStatusFilter] = useState(TASK_FILTERS[0])
    const [extractOpen, setExtractOpen] = useState(false)
    /** Chrome downloads the extension paused — shown raw in a FIFO of modals,
     *  never probed; a task is only added when the user confirms. */
    const [intercepts, setIntercepts] = useState<InterceptJob[]>([])
    const intercept = intercepts[0] ?? null
    /** Gid whose torrent file picker is open (metadata arrived / row action). */
    const [picker, setPicker] = useState<string | null>(null)
    /** Gid whose details drawer is open. */
    const [infoGid, setInfoGid] = useState<string | null>(null)
    /** Version of the update already installed by the Rust updater task —
     *  the banner offers the restart since it kills the Python backend. */
    const [updateReady, setUpdateReady] = useState<{ version: string } | null>(null)

    const url = raw.trim()

    useEffect(() => {
        document.title =
            page === 'settings'
                ? 'Settings — DownloadAnything'
                : 'DownloadAnything — media extractor'
    }, [page])

    // Live updates stream continuously over WebSocket via server-pushed
    // downloads-snapshot and engine-status frames on connect, progress, and actions.
    useEffect(() => {
        let dead = false
        const offs: (() => void)[] = []
        onDownloads((s) => setSnap(s)).then((f) => (dead ? f() : offs.push(f)))
        onEngine((e) => setEngine(e)).then((f) => (dead ? f() : offs.push(f)))
        return () => {
            dead = true
            offs.forEach((f) => {
                f()
            })
        }
    }, [])

    // App-icon speed readout: total download rate from the stat block.
    useEffect(() => {
        const dl = Number(snap?.stat?.downloadSpeed ?? 0)
        setSpeedIndicator(dl > 0 ? fmtBytesCompact(dl) : null)
    }, [snap])

    const act = async (gid: string, action: TaskUiAction) => {
        if (action === 'selectFiles') {
            setPicker(gid)
            return
        }
        if (action === 'info') {
            setInfoGid(gid)
            return
        }
        const pending = pendingControls.current
        if (pending.has(gid) || pending.has('-') || (gid === '-' && pending.size > 0)) return
        pending.set(gid, action)
        setPendingActions(Object.fromEntries(pending))
        try {
            await downloadControl(gid, action)
        } catch (e) {
            toast.danger(`${action} failed`, { description: errMsg(e) })
        } finally {
            pending.delete(gid)
            setPendingActions(Object.fromEntries(pending))
        }
    }

    const probe = async (
        input: string,
        extra?: {
            referer?: string
            contexts?: RequestContext[]
            title?: string
            thumbnail?: string
        },
    ) => {
        if (probingNow.has(input)) return
        probingNow.add(input)
        focusWindow()
        const id = ++jobSeq
        // Each job is its own modal — jobs accumulate, none replace another.
        const addJob = (job: Job) => setJobs((js) => [...js, job])
        // Magnets and .torrent URLs are not yt-dlp material — the torrent card
        // inspects them and adds them through the libtorrent path.
        if (isMagnet(input) || isTorrentUrl(input)) {
            addJob({
                id,
                input,
                contexts: extra?.contexts,
                referer: extra?.referer,
                state: 'torrent' as const,
            })
            probingNow.delete(input)
            return
        }
        // A URL naming a non-media file never yields media — probing would fetch
        // the bytes only to scrape them. The file card adds it directly.
        if (isFileUrl(input)) {
            addJob({
                id,
                input,
                contexts: extra?.contexts,
                referer: extra?.referer,
                state: 'file' as const,
            })
            probingNow.delete(input)
            return
        }
        addJob({
            id,
            input,
            contexts: extra?.contexts,
            referer: extra?.referer,
            state: 'running' as const,
        })
        // Saved settings are merged server-side — only per-call data rides here.
        const opts: ExtractOptions = {
            ...(extra?.referer ? { referer: extra.referer } : {}),
            ...(extra?.contexts?.length ? { contexts: extra.contexts } : {}),
            ...(extra?.title ? { title: extra.title } : {}),
            ...(extra?.thumbnail ? { thumbnail: extra.thumbnail } : {}),
        }
        try {
            const [result] = await extractMedia([input], opts)
            if (!result) throw new Error('no result')
            setJobs((js) =>
                js.map((j) => (j.id === id ? { ...j, state: 'done' as const, result } : j)),
            )
        } catch (e) {
            const fatal = errMsg(e)
            logError(`probe ${input}`, e)
            setJobs((js) => js.map((j) => (j.id === id ? { ...j, state: 'failed', fatal } : j)))
        } finally {
            probingNow.delete(input)
            focusWindow()
        }
    }

    const run = async () => {
        if (!url || busy) return
        setBusy(true)
        await probe(url)
        setBusy(false)
    }

    const dismissJob = (id: number) => setJobs((js) => js.filter((j) => j.id !== id))

    /** .torrent files the OS handed to the app (double-click, icon drop) —
     *  same inspect card as a picked file, one job per path. */
    const openTorrentPaths = async (paths: string[]) => {
        if (!paths.length) return
        const next: Job[] = []
        for (const p of paths) {
            try {
                const bytes = new Uint8Array(await readTorrentFile(p))
                next.push({
                    id: ++jobSeq,
                    input: p.split(/[\\/]/).pop() || p,
                    torrent: bytesToB64(bytes),
                    state: 'torrent' as const,
                })
            } catch (e) {
                toast.danger('Could not read torrent file', { description: errMsg(e) })
            }
        }
        if (next.length) setJobs((js) => [...js, ...next])
    }

    // Extension pushes: raise the window; intercepted Chrome downloads queue
    // for the modal (the browser copy is already cancelled ext-side — the
    // sheet only decides whether DownloadAnything fetches it), page pushes
    // probe in-app. The unsubscribe is synchronous; StrictMode's remount
    // cleans up cleanly.
    const handlePush = useEffectEvent((p: PushPayload) => {
        focusWindow()
        if (p.download) {
            const download = p.download
            setIntercepts((q) =>
                download.id != null && q.some((j) => j.dl.id === download.id)
                    ? q
                    : [...q, { dl: download, referer: p.referer, contexts: p.contexts }],
            )
            return
        }
        probe(p.url, {
            referer: p.referer,
            contexts: p.contexts,
            title: p.title,
            thumbnail: p.thumbnail,
        })
    })
    useEffect(() => onPush(handlePush), [])

    // OS-opened .torrent files: drain anything queued before this listener
    // existed (cold start), then subscribe for opens on the running app.
    const drainTorrentPaths = useEffectEvent(() => {
        takePendingTorrents()
            .then((paths) => openTorrentPaths(paths))
            .catch(() => {})
    })
    useEffect(() => {
        let dead = false
        let off: (() => void) | undefined
        drainTorrentPaths()
        onTorrentFiles(() => {
            drainTorrentPaths()
        }).then((u) => {
            if (dead) u()
            else off = u
        })
        return () => {
            dead = true
            off?.()
        }
    }, [])

    // Rust updater task: fires once when a new release finished installing.
    useEffect(() => {
        let dead = false
        let off: (() => void) | undefined
        onUpdateReady(setUpdateReady).then((u) => {
            if (dead) u()
            else off = u
        })
        return () => {
            dead = true
            off?.()
        }
    }, [])

    const q = query.trim().toLowerCase()
    const tasks = useMemo(() => (snap ? tasksFor(snap) : []), [snap])

    // Every snapshot push re-renders the shell; these derivations are O(tasks)
    // and must not run again unless their inputs actually changed.
    const filtered = useMemo(
        () =>
            tasks.filter(
                (d) => statusFilter.matches(d) && (!q || taskName(d).toLowerCase().includes(q)),
            ),
        [tasks, statusFilter, q],
    )
    const sorted = useMemo(
        () =>
            [...filtered].sort(
                (a, b) =>
                    (b.createdAt ?? b.downloadanything?.createdAt ?? 0) -
                    (a.createdAt ?? a.downloadanything?.createdAt ?? 0),
            ),
        [filtered],
    )

    const selectTask = (gid: string, shiftKey: boolean, toggleKey: boolean) => {
        const ids = sorted.map((d) => d.gid)
        const index = ids.indexOf(gid)
        if (index < 0) return
        if (shiftKey && selectionAnchor.current) {
            const anchor = ids.indexOf(selectionAnchor.current)
            if (anchor >= 0) {
                const start = Math.min(anchor, index)
                const end = Math.max(anchor, index)
                setSelected(new Set(ids.slice(start, end + 1)))
                return
            }
        }
        if (toggleKey) {
            setSelected((prev) => {
                const next = new Set(prev)
                if (next.has(gid)) next.delete(gid)
                else next.add(gid)
                return next
            })
        } else if (selected.size === 1 && selected.has(gid)) {
            setSelected(new Set())
            selectionAnchor.current = null
            return
        } else {
            setSelected(new Set([gid]))
        }
        selectionAnchor.current = gid
    }
    const removeTask = async (gid: string) => {
        await act(gid, 'remove')
        setSelected((prev) => {
            const next = new Set(prev)
            next.delete(gid)
            return next
        })
        if (selectionAnchor.current === gid) {
            selectionAnchor.current = null
        }
    }

    // A magnet parked after its metadata arrived (status 'selecting') opens
    // the file picker once — the row keeps a "select files" button for later.
    const pickerSeen = useRef(new Set<string>())
    useEffect(() => {
        if (!snap) return
        for (const d of [...snap.active, ...snap.waiting, ...snap.stopped]) {
            if (
                d.status === 'selecting' &&
                (d.files?.length ?? 0) > 1 &&
                !pickerSeen.current.has(d.gid)
            ) {
                pickerSeen.current.add(d.gid)
                setPicker(d.gid)
            }
        }
    }, [snap])

    const hasActive = (snap?.active.length ?? 0) > 0 || (snap?.waiting.length ?? 0) > 0
    const hasPaused = snap?.stopped.some((d) => d.status === 'paused') ?? false
    const hasStopped = snap?.stopped.some((d) => isDoneStatus(d.status)) ?? false
    const bulkBusy = Object.keys(pendingActions).length > 0

    const filterTabs = useMemo(
        () =>
            TASK_FILTERS.map((filter) => ({
                filter,
                count: tasks.filter(filter.matches).length,
            })),
        [tasks],
    )

    const engineTone =
        engine == null ? 'var(--queued)' : engine.running ? 'var(--success)' : 'var(--danger)'
    const engineLabel =
        engine == null ? 'Connecting…' : engine.running ? 'Engine ready' : 'Engine offline'
    const engineTitle =
        engine?.error ||
        (engine?.running ? `Engine active: ${engine.version ?? 'yt-dlp'}` : 'Engine stopped')

    return (
        <div className="relative flex h-dvh w-full flex-col overflow-hidden bg-background">
            <a href="#main-content" className="skip-link">
                Skip to content
            </a>
            <Toast.Provider placement="bottom end" />

            {page === 'settings' ? (
                <div className="min-h-0 flex-1">
                    <SettingsPage onBack={() => setPage('downloads')} />
                </div>
            ) : (
                <div className="flex min-h-0 flex-1 flex-col">
                    <header className="chrome flex h-14 shrink-0 items-center justify-between gap-4 px-4 sm:px-6">
                        <div className="flex min-w-0 items-center gap-3 sm:gap-4">
                            <div className="flex shrink-0 items-center gap-2.5">
                                <LogoMark size={18} />
                                <span className="text-body font-semibold tracking-[-0.015em] text-foreground sm:text-title">
                                    DownloadAnything
                                </span>
                            </div>
                            <span
                                aria-hidden="true"
                                className="size-1.75 shrink-0 rounded-full sm:hidden"
                                style={{ backgroundColor: engineTone }}
                                title={engineTitle}
                            />
                            <span
                                aria-hidden="true"
                                className="hidden h-3.5 w-px bg-border sm:block"
                            />
                            <StatusMark
                                tone={engineTone}
                                dataTone={engine?.running === false ? 'error' : 'neutral'}
                                title={engineTitle}
                                className="hidden sm:inline-flex"
                            >
                                {engineLabel}
                            </StatusMark>
                        </div>

                        <div className="flex shrink-0 items-center gap-2">
                            <IconBtn size="md" label="Settings" onPress={() => setPage('settings')}>
                                <Gear width={16} height={16} />
                            </IconBtn>
                            <Button
                                variant="primary"
                                size="sm"
                                className="gap-1.5"
                                onPress={() => setExtractOpen(true)}
                            >
                                <Plus width={14} height={14} aria-hidden="true" />
                                <span>Extract</span>
                            </Button>
                        </div>
                    </header>

                    {tasks.length > 0 && (
                        <div className="flex shrink-0 flex-col gap-2.5 border-b border-separator bg-background-secondary px-4 py-2.5 sm:flex-row sm:items-center sm:justify-between sm:gap-4 sm:px-6">
                            <div className="flex min-w-0 items-center gap-2 overflow-x-auto pb-0.5 sm:pb-0">
                                <fieldset
                                    aria-label="Filter by download status"
                                    className="capsule m-0 min-w-0 shrink-0"
                                >
                                    {filterTabs.map(({ filter: t, count }) => {
                                        const active = statusFilter.id === t.id
                                        return (
                                            <button
                                                key={t.id}
                                                type="button"
                                                aria-pressed={active}
                                                onClick={() => setStatusFilter(t)}
                                                className={`relative inline-flex h-7 shrink-0 items-center rounded-full border px-2 text-caption font-medium transition-colors active:scale-[0.97] sm:px-2.5 sm:text-meta ${
                                                    active
                                                        ? 'border-border-secondary bg-surface-secondary text-foreground'
                                                        : 'border-transparent text-muted hover:bg-(--state-hover-bg) hover:text-foreground'
                                                }`}
                                            >
                                                <span>{t.label}</span>
                                                <span
                                                    className={`ms-1 font-mono text-caption tabular-nums sm:ms-1.5 ${
                                                        active
                                                            ? 'text-foreground-secondary'
                                                            : 'text-muted'
                                                    }`}
                                                >
                                                    {count}
                                                </span>
                                            </button>
                                        )
                                    })}
                                </fieldset>
                                {(query || statusFilter.id !== 'all') && (
                                    <span className="shrink-0 font-mono text-caption tabular-nums text-muted">
                                        {sorted.length} shown
                                    </span>
                                )}
                                {selected.size > 0 && (
                                    <button
                                        type="button"
                                        onClick={() => {
                                            setSelected(new Set())
                                            selectionAnchor.current = null
                                        }}
                                        className="shrink-0 rounded-full border border-border bg-surface-secondary px-2.5 py-1 font-mono text-caption tabular-nums text-foreground-secondary transition-colors hover:border-border-secondary hover:text-foreground"
                                    >
                                        {selected.size} selected · Clear
                                    </button>
                                )}
                            </div>

                            <div className="flex items-center gap-2 sm:shrink-0">
                                <SearchField
                                    aria-label="Filter downloads"
                                    value={query}
                                    onChange={setQuery}
                                    className="min-w-0 flex-1 sm:w-56 sm:flex-initial"
                                >
                                    <SearchField.Group className="h-9">
                                        <SearchField.SearchIcon />
                                        <SearchField.Input placeholder="Filter downloads…" />
                                        <SearchField.ClearButton aria-label="Clear filter" />
                                    </SearchField.Group>
                                </SearchField>

                                <fieldset
                                    aria-label="Queue batch actions"
                                    className="capsule m-0 min-w-0 shrink-0"
                                >
                                    <IconBtn
                                        label="Pause all"
                                        onPress={() => act('-', 'pauseAll')}
                                        isDisabled={!hasActive || bulkBusy}
                                        className="h-7! w-7!"
                                    >
                                        <Pause width={13} height={13} />
                                    </IconBtn>
                                    <IconBtn
                                        label="Resume all"
                                        onPress={() => act('-', 'unpauseAll')}
                                        isDisabled={!hasPaused || bulkBusy}
                                        className="h-7! w-7!"
                                    >
                                        <Play width={13} height={13} />
                                    </IconBtn>
                                    <IconBtn
                                        label="Clear finished"
                                        onPress={() => act('-', 'purge')}
                                        isDisabled={!hasStopped || bulkBusy}
                                        danger
                                        className="h-7! w-7!"
                                    >
                                        <TrashBin width={13} height={13} />
                                    </IconBtn>
                                </fieldset>
                            </div>
                        </div>
                    )}

                    {snap?.error && (
                        <div className="px-4 pt-4 sm:px-6">
                            <StatusAlert status="warning">
                                <span title={snap.error}>{snap.error}</span>
                            </StatusAlert>
                        </div>
                    )}

                    {updateReady && (
                        <div className="px-4 pt-4 sm:px-6">
                            <StatusAlert
                                status="success"
                                title={`Update installed — v${updateReady.version}`}
                            >
                                <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
                                    <span>
                                        Restart DownloadAnything to finish updating. Active
                                        downloads keep running until then.
                                    </span>
                                    <div className="flex items-center gap-1.5">
                                        <Button
                                            size="sm"
                                            variant="primary"
                                            className="shrink-0"
                                            onPress={() =>
                                                restartApp().catch((e) =>
                                                    logError('restart after update', e),
                                                )
                                            }
                                        >
                                            Restart
                                        </Button>
                                        <CloseButton
                                            aria-label="Dismiss update banner"
                                            onPress={() => setUpdateReady(null)}
                                        />
                                    </div>
                                </div>
                            </StatusAlert>
                        </div>
                    )}

                    <main
                        id="main-content"
                        tabIndex={-1}
                        className="flex min-h-0 flex-1 flex-col outline-none"
                    >
                        <h1 className="sr-only">DownloadAnything downloads</h1>
                        <ScrollShadow className="min-h-0 flex-1 overflow-y-auto">
                            <div className="mx-auto flex min-h-full w-full max-w-6xl flex-col px-4 pt-3 pb-16 sm:px-6">
                                {sorted.length === 0 ? (
                                    <div className="m-auto w-full">
                                        {snap === null ? (
                                            <EmptyState
                                                icon={<Spinner size="sm" />}
                                                text="Connecting to the engine"
                                                hint="Waiting for the local backend to come up."
                                            />
                                        ) : snap.error && tasks.length === 0 ? (
                                            <EmptyState
                                                icon={
                                                    <TriangleExclamation width={20} height={20} />
                                                }
                                                text="Engine unreachable"
                                                hint={snap.error}
                                            />
                                        ) : (
                                            <EmptyState
                                                icon={<Tray width={20} height={20} />}
                                                text={
                                                    query || statusFilter.id !== 'all'
                                                        ? 'No matching tasks'
                                                        : 'No downloads yet'
                                                }
                                                hint={
                                                    query || statusFilter.id !== 'all'
                                                        ? `No tasks match ${
                                                              query
                                                                  ? `“${query}”`
                                                                  : `the ${statusFilter.id} filter`
                                                          }. Reset the filter to view all downloads.`
                                                        : 'Paste a media link to extract it, or send a page from the browser extension.'
                                                }
                                                meta={
                                                    query || statusFilter.id !== 'all'
                                                        ? undefined
                                                        : 'Web pages · HLS / DASH · Torrents · Direct files'
                                                }
                                                action={
                                                    query || statusFilter.id !== 'all' ? (
                                                        <Button
                                                            variant="secondary"
                                                            size="sm"
                                                            className="mt-1"
                                                            onPress={() => {
                                                                setQuery('')
                                                                setStatusFilter(TASK_FILTERS[0])
                                                            }}
                                                        >
                                                            Reset filters
                                                        </Button>
                                                    ) : (
                                                        <Button
                                                            variant="primary"
                                                            size="sm"
                                                            className="mt-1 gap-1.5"
                                                            onPress={() => setExtractOpen(true)}
                                                        >
                                                            <Plus width={14} height={14} />
                                                            Extract media
                                                        </Button>
                                                    )
                                                }
                                            />
                                        )}
                                    </div>
                                ) : (
                                    <DownloadsView
                                        items={sorted}
                                        act={act}
                                        pendingActions={pendingActions}
                                        controlsDisabled={!!pendingActions['-']}
                                        selected={selected}
                                        onSelect={selectTask}
                                        onDelete={(gid) => void removeTask(gid)}
                                    />
                                )}
                            </div>
                        </ScrollShadow>
                    </main>
                </div>
            )}

            <ExtractDialog
                raw={raw}
                setRaw={setRaw}
                busy={busy}
                ready={!!url}
                run={run}
                open={extractOpen}
                setOpen={setExtractOpen}
            />
            {jobs.map((job) => (
                <ProbeModal key={job.id} job={job} onClose={() => dismissJob(job.id)} />
            ))}
            {intercept && (
                <InterceptModal
                    key={intercept.dl.id ?? intercept.dl.finalUrl ?? intercept.dl.url}
                    job={intercept}
                    onClose={() => setIntercepts((q) => q.slice(1))}
                />
            )}
            <TorrentPickerDialog
                key={picker ?? 'none'}
                item={picker ? tasks.find((d) => d.gid === picker) : undefined}
                onClose={() => setPicker(null)}
            />
            <TaskInfoDrawer
                item={infoGid ? tasks.find((d) => d.gid === infoGid) : undefined}
                act={act}
                pendingAction={infoGid ? pendingActions[infoGid] : undefined}
                controlsDisabled={!!pendingActions['-']}
                onClose={() => setInfoGid(null)}
            />
        </div>
    )
}

function EmptyState({
    icon,
    text,
    hint,
    meta,
    action,
}: {
    icon: React.ReactNode
    text: string
    hint: string
    meta?: string
    action?: React.ReactNode
}) {
    return (
        <div className="surface-panel mx-auto flex w-full max-w-md flex-col items-center justify-center gap-4 px-6 py-12 text-center">
            <div className="surface-nested flex size-12 items-center justify-center text-muted">
                {icon}
            </div>
            <div className="flex flex-col gap-1.5">
                <h2 className="text-display font-semibold text-foreground">{text}</h2>
                <p className="mx-auto max-w-[46ch] text-pretty text-body text-muted">{hint}</p>
            </div>
            {action}
            {meta && <p className="font-mono text-caption text-muted">{meta}</p>}
        </div>
    )
}
