/** Settings page: the tab shell, the draft state and the save/reset actions.
 *  Each pane lives in `settings/` and owns its own fields. */

import {
    ArrowDownToLine,
    ArrowLeft,
    Filmstrip,
    FolderOpen,
    Gear,
    Globe,
    Magnet,
    Puzzle,
} from '@gravity-ui/icons'
import { Button, ScrollShadow, Tabs, toast } from '@heroui/react'
import { useEffect, useEffectEvent, useRef, useState } from 'react'
import { ConfirmDialog, StatusLine } from './components/settings-form'
import { errMsg } from './fmt'
import { DownloadsPane } from './settings/downloads'
import { EnginePane } from './settings/engine'
import { ExtensionPane } from './settings/extension'
import { ExtractionPane } from './settings/extraction'
import { MediaPane } from './settings/media'
import { OutputPane } from './settings/output'
import { TorrentsPane } from './settings/torrents'
import {
    engineStatus,
    getAppSettings,
    getDefaultSettings,
    getYtDlpInfo,
    inTauri,
    logError,
    saveAppSettings,
    setAutostart,
} from './tauri'
import type { AppSettings, EngineStatus, YtDlpInfo } from './types'

type SettingsTab =
    'extraction' | 'downloads' | 'torrents' | 'media' | 'output' | 'extension' | 'engine'

const TABS: { id: SettingsTab; label: string; icon: React.ReactNode }[] = [
    {
        id: 'extraction',
        label: 'Extraction',
        icon: <Globe width={15} height={15} />,
    },
    {
        id: 'downloads',
        label: 'Downloads',
        icon: <ArrowDownToLine width={15} height={15} />,
    },
    {
        id: 'torrents',
        label: 'Torrents',
        icon: <Magnet width={15} height={15} />,
    },
    {
        id: 'media',
        label: 'Media',
        icon: <Filmstrip width={15} height={15} />,
    },
    {
        id: 'output',
        label: 'Output',
        icon: <FolderOpen width={15} height={15} />,
    },
    {
        id: 'extension',
        label: 'Extension',
        icon: <Puzzle width={15} height={15} />,
    },
    {
        id: 'engine',
        label: 'Engine & RPC',
        icon: <Gear width={15} height={15} />,
    },
]

/** Numeric field parser — empty clears to undefined, invalid input never
 *  propagates NaN into settings (JSON would serialize it as null). */
export function SettingsPage({ onBack }: { onBack: () => void }) {
    const [tab, setTab] = useState<SettingsTab>('extraction')
    const [draft, setDraft] = useState<AppSettings | null>(null)
    const [status, setStatus] = useState<EngineStatus | null>(null)
    const [ytdlpInfo, setYtdlpInfo] = useState<YtDlpInfo | null>(null)
    const [saving, setSaving] = useState(false)
    const [savedTick, setSavedTick] = useState(false)
    const [defaults, setDefaults] = useState<AppSettings | null>(null)
    const saveTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
    const pendingDraft = useRef<AppSettings | null>(null)
    const pendingPatch = useRef<Partial<AppSettings> | null>(null)
    const savingRef = useRef(false)
    const lastSaved = useRef<AppSettings | null>(null)

    useEffect(() => {
        getAppSettings()
            .then((s) => {
                setDraft(s)
                lastSaved.current = s
            })
            .catch((e) => {
                logError('settings load', e)
                setDraft(null)
            })
        engineStatus()
            .then(setStatus)
            .catch((e) => {
                logError('engine status', e)
                setStatus(null)
            })
        getYtDlpInfo()
            .then(setYtdlpInfo)
            .catch((e) => {
                logError('ytdlp info', e)
                setYtdlpInfo(null)
            })
        getDefaultSettings()
            .then(setDefaults)
            .catch((e) => logError('settings defaults', e))
    }, [])

    const saveDraft = async (next: AppSettings, patch: Partial<AppSettings> = next) => {
        if (savingRef.current) {
            pendingDraft.current = next
            pendingPatch.current = { ...(pendingPatch.current ?? {}), ...patch }
            return
        }
        savingRef.current = true
        setSaving(true)
        try {
            await saveAppSettings(patch)
            if (
                inTauri() &&
                typeof next.runOnStartup === 'boolean' &&
                next.runOnStartup !== lastSaved.current?.runOnStartup
            ) {
                try {
                    await setAutostart(next.runOnStartup)
                } catch (e) {
                    logError('autostart', e)
                    toast.danger('Startup setting not applied', {
                        description: errMsg(e),
                    })
                }
            }
            lastSaved.current = next
            setSavedTick(true)
            setTimeout(() => setSavedTick(false), 1500)
        } catch (e) {
            logError('settings save', e)
            toast.danger('Settings not saved', { description: errMsg(e) })
        } finally {
            savingRef.current = false
            setSaving(false)
            const queued = pendingDraft.current
            const queuedPatch = pendingPatch.current
            pendingDraft.current = null
            pendingPatch.current = null
            if (queued) void saveDraft(queued, queuedPatch ?? queued)
        }
    }

    const scheduleSave = (next: AppSettings, patch: Partial<AppSettings> = next) => {
        pendingDraft.current = next
        pendingPatch.current = { ...(pendingPatch.current ?? {}), ...patch }
        if (saveTimer.current) clearTimeout(saveTimer.current)
        saveTimer.current = setTimeout(() => {
            saveTimer.current = null
            const queued = pendingDraft.current
            const queuedPatch = pendingPatch.current
            pendingDraft.current = null
            pendingPatch.current = null
            if (queued) void saveDraft(queued, queuedPatch ?? queued)
        }, 400)
    }

    const setField = <K extends keyof AppSettings>(k: K, v: AppSettings[K]) => {
        if (!draft) return
        const next = { ...draft, [k]: v }
        setDraft(next)
        scheduleSave(next, { [k]: v })
    }

    const saveNow = async () => {
        if (saveTimer.current) {
            clearTimeout(saveTimer.current)
            saveTimer.current = null
        }
        const queued = pendingDraft.current
        const queuedPatch = pendingPatch.current
        pendingDraft.current = null
        pendingPatch.current = null
        const target = queued ?? draft
        if (target) await saveDraft(target, queuedPatch ?? target)
    }

    const handleBack = async () => {
        await saveNow()
        onBack()
    }

    // Cmd/Ctrl+S flushes immediately; every field otherwise saves on a short
    // debounce.
    const saveFromShortcut = useEffectEvent(saveNow)
    useEffect(() => {
        const onKey = (e: KeyboardEvent) => {
            if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's') {
                e.preventDefault()
                void saveFromShortcut()
            }
        }
        window.addEventListener('keydown', onKey)
        return () => window.removeEventListener('keydown', onKey)
    }, [])

    useEffect(
        () => () => {
            if (saveTimer.current) clearTimeout(saveTimer.current)
        },
        [],
    )

    return (
        <div className="page-enter flex h-full flex-col overflow-hidden bg-background">
            <header className="chrome flex h-13 shrink-0 items-center gap-2 px-4 sm:gap-4 sm:px-6">
                <Button
                    variant="ghost"
                    size="sm"
                    aria-label="Back to Downloads"
                    className="-ms-1.5 shrink-0 gap-1.5 text-muted sm:-ms-2"
                    onPress={() => void handleBack()}
                >
                    <ArrowLeft width={14} height={14} aria-hidden="true" />
                    <span className="hidden sm:inline">Downloads</span>
                </Button>
                <h1 className="shrink-0 text-title font-semibold tracking-[-0.014em] text-foreground">
                    Settings
                </h1>
                {status && (
                    <span className="hidden shrink-0 sm:inline-flex">
                        <StatusLine tone={status.running ? 'success' : 'danger'}>
                            {status.running ? 'Engine ready' : 'Engine offline'}
                        </StatusLine>
                    </span>
                )}

                <div className="ms-auto flex shrink-0 items-center gap-2 sm:gap-3">
                    <span
                        className="whitespace-nowrap text-caption text-muted sm:text-meta"
                        aria-live="polite"
                    >
                        {saving ? (
                            'Saving…'
                        ) : savedTick ? (
                            'Saved'
                        ) : (
                            <span className="hidden md:inline">Changes save automatically</span>
                        )}
                    </span>
                    {defaults && (
                        <ConfirmDialog
                            trigger="Reset to defaults"
                            heading="Reset all settings?"
                            body="Every field returns to its default and saves immediately."
                            confirm="Reset defaults"
                            onConfirm={() => {
                                const next = { ...defaults, apiToken: draft?.apiToken ?? '' }
                                setDraft(next)
                                scheduleSave(next)
                            }}
                        />
                    )}
                </div>
            </header>

            <Tabs
                orientation="vertical"
                selectedKey={tab}
                onSelectionChange={(k) => setTab(String(k) as SettingsTab)}
                className="flex min-h-0 flex-1 flex-col gap-0 lg:flex-row"
            >
                <nav
                    aria-label="Settings sections"
                    className="chrome flex shrink-0 items-center overflow-x-auto px-4 py-2 lg:hidden"
                >
                    <div className="capsule shrink-0">
                        {TABS.map((t) => {
                            const active = tab === t.id
                            return (
                                <button
                                    key={t.id}
                                    type="button"
                                    aria-current={active ? 'page' : undefined}
                                    onClick={() => setTab(t.id)}
                                    className={`press-tactile flex h-7 shrink-0 items-center gap-1.5 rounded-full border px-2.5 text-meta font-medium outline-none transition-colors focus-visible:ring-2 focus-visible:ring-focus ${
                                        active
                                            ? 'border-border-secondary bg-surface-secondary text-foreground'
                                            : 'border-transparent text-muted hover:bg-(--state-hover-bg) hover:text-foreground'
                                    }`}
                                >
                                    <span className="shrink-0" aria-hidden="true">
                                        {t.icon}
                                    </span>
                                    <span className="whitespace-nowrap">{t.label}</span>
                                </button>
                            )
                        })}
                    </div>
                </nav>

                <aside className="hidden w-58 shrink-0 flex-col border-e border-border bg-background-secondary p-3 lg:flex">
                    <Tabs.ListContainer className="rounded-none bg-transparent">
                        <Tabs.List aria-label="Settings sections" className="w-full gap-0.5 p-0">
                            {TABS.map((t) => (
                                <Tabs.Tab
                                    key={t.id}
                                    id={t.id}
                                    aria-label={t.label}
                                    className="press-tactile h-9 w-full min-w-0 justify-start gap-2.5 rounded-md px-3 text-left text-body font-medium text-muted transition-colors data-selected:text-foreground"
                                >
                                    <span className="shrink-0" aria-hidden="true">
                                        {t.icon}
                                    </span>
                                    <span className="truncate">{t.label}</span>
                                    <Tabs.Indicator className="rounded-md" />
                                </Tabs.Tab>
                            ))}
                        </Tabs.List>
                    </Tabs.ListContainer>

                    <div className="surface-panel density-compact mt-auto flex flex-col gap-1 p-3">
                        <div className="flex items-center justify-between gap-2">
                            <span className="eyebrow">Runtime</span>
                            <span
                                aria-hidden="true"
                                className={`size-1.5 shrink-0 rounded-full ${
                                    status?.running ? 'bg-success' : 'bg-danger'
                                }`}
                            />
                        </div>
                        <span className="truncate font-mono text-caption text-foreground-secondary">
                            {status?.version?.split(' · ')[0] ?? 'Engine offline'}
                        </span>
                        {status?.version?.includes(' · ') && (
                            <span className="truncate font-mono text-caption text-muted">
                                {status.version.split(' · ')[1]}
                            </span>
                        )}
                    </div>
                </aside>

                <ScrollShadow className="min-h-0 flex-1 overflow-y-auto">
                    <main
                        id="main-content"
                        className="settings-content mx-auto w-full max-w-248 px-4 py-6 sm:px-6 sm:py-8 lg:px-10 lg:py-9"
                    >
                        <Tabs.Panel id="extraction" className="ms-0 p-0 outline-none">
                            <ExtractionPane
                                draft={draft}
                                setField={setField}
                                ytdlpInfo={ytdlpInfo}
                            />
                        </Tabs.Panel>
                        <Tabs.Panel id="downloads" className="ms-0 p-0 outline-none">
                            <DownloadsPane draft={draft} setField={setField} />
                        </Tabs.Panel>
                        <Tabs.Panel id="torrents" className="ms-0 p-0 outline-none">
                            <TorrentsPane draft={draft} setField={setField} />
                        </Tabs.Panel>
                        <Tabs.Panel id="media" className="ms-0 p-0 outline-none">
                            <MediaPane draft={draft} setField={setField} />
                        </Tabs.Panel>
                        <Tabs.Panel id="output" className="ms-0 p-0 outline-none">
                            <OutputPane draft={draft} setField={setField} />
                        </Tabs.Panel>
                        <Tabs.Panel id="extension" className="ms-0 p-0 outline-none">
                            <ExtensionPane />
                        </Tabs.Panel>
                        <Tabs.Panel id="engine" className="ms-0 p-0 outline-none">
                            <EnginePane
                                draft={draft}
                                status={status}
                                ytdlpInfo={ytdlpInfo}
                                setField={setField}
                                setDraft={setDraft}
                            />
                        </Tabs.Panel>
                    </main>
                </ScrollShadow>
            </Tabs>
        </div>
    )
}
