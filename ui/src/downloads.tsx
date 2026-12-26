import {
    ArrowRotateLeft,
    ChevronDown,
    CircleCheck,
    CircleDashed,
    CircleInfo,
    CircleXmark,
    FolderOpen,
    ListCheck,
    Magnet,
    Pause,
    Play,
    TrashBin,
} from '@gravity-ui/icons'
import { Button, Disclosure, ProgressBar } from '@heroui/react'
import { Fragment, useState } from 'react'
import { StatusAlert } from './components/status-alert'
import { TaskStatusMark } from './components/task-status'
import { describeFile } from './filter'
import { fmtBytes, fmtDuration } from './fmt'
import { IconBtn } from './icon-btn'
import type { PendingTaskActions, TaskAction, TaskUiAction } from './status'
import { taskEta, taskFlags, taskName, taskProgress, taskState, taskTotalBytes } from './tasks'
import { thumbUrl } from './tauri'
import type { DownloadInfo, PlaylistTaskItem } from './types'

function Dot() {
    return (
        <span aria-hidden="true" className="hidden shrink-0 text-muted sm:inline">
            ·
        </span>
    )
}

export function DownloadsView({
    items,
    act,
    pendingActions,
    controlsDisabled = false,
    selected,
    onSelect,
    onDelete,
}: {
    items: DownloadInfo[]
    act: (gid: string, action: TaskUiAction) => void
    pendingActions?: PendingTaskActions
    controlsDisabled?: boolean
    selected?: ReadonlySet<string>
    onSelect?: (gid: string, shiftKey: boolean, toggleKey: boolean) => void
    onDelete?: (gid: string) => void
}) {
    return (
        <div
            role="listbox"
            aria-label="Downloads"
            aria-multiselectable
            className="surface-panel flex flex-col gap-1 p-1.5"
        >
            {items.map((d) => (
                <DlRow
                    key={d.gid}
                    d={d}
                    act={act}
                    pendingAction={pendingActions?.[d.gid]}
                    controlsDisabled={controlsDisabled}
                    selected={!!selected?.has(d.gid)}
                    onSelect={onSelect}
                    onDelete={onDelete}
                />
            ))}
        </div>
    )
}

function DlRow({
    d,
    act,
    pendingAction,
    controlsDisabled,
    selected,
    onSelect,
    onDelete,
}: {
    d: DownloadInfo
    act: (gid: string, action: TaskUiAction) => void
    pendingAction?: TaskAction
    controlsDisabled: boolean
    selected: boolean
    onSelect?: (gid: string, shiftKey: boolean, toggleKey: boolean) => void
    onDelete?: (gid: string) => void
}) {
    const name = taskName(d)
    const q = d.downloadanything?.quality
    const streamVideo = (d.stream?.tracks ?? []).find((t) => t.kind === 'video')
    const streamAudio = (d.stream?.tracks ?? []).find((t) => t.kind === 'audio')
    const quality = q?.audioOnly
        ? 'audio'
        : q?.height
          ? `${q.height}p`
          : streamVideo?.label || (streamAudio ? 'audio' : '')
    const frags = d.fragments
    const progress = taskProgress(d)
    const doneBytes = Number(d.completedLength ?? 0)
    const totalBytes = taskTotalBytes(d)
    const speed = Number(d.downloadSpeed ?? 0)
    const eta = taskEta(d)
    const {
        done: isComplete,
        paused: isPaused,
        error: isError,
        selecting: isSelecting,
        active: isActive,
        processing: isProcessing,
    } = taskFlags(d)
    const disabled = controlsDisabled || !!pendingAction
    const state = taskState(d)
    const bt = d.bittorrent
    const pl = d.playlist
    const plItems = pl?.items ?? []
    const plDone = plItems.filter((i) => i.status === 'complete').length

    const stats = new Set<string>()
    if (totalBytes > 0) {
        stats.add(
            !isComplete && doneBytes > 0
                ? `${fmtBytes(Math.min(doneBytes, totalBytes))} / ${fmtBytes(totalBytes)}`
                : fmtBytes(totalBytes),
        )
    } else if (doneBytes > 0) {
        stats.add(fmtBytes(doneBytes))
    }
    if (plItems.length > 0) {
        stats.add(`${plDone}/${plItems.length} items`)
    } else if (frags) {
        stats.add(
            frags.total > 0 ? `${frags.done}/${frags.total} segments` : `${frags.done} segments`,
        )
    } else if (progress != null && !isComplete) {
        stats.add(`${Math.min(100, progress * 100).toFixed(1)}%`)
    }
    if (eta) stats.add(`ETA ${eta}`)
    if (bt) {
        if (bt.state === 'downloadingMetadata') stats.add('Fetching metadata')
        else if (bt.state === 'checking') stats.add('Checking data')
        if (Number(bt.numPeers) > 0) {
            stats.add(`${bt.numPeers} peers`)
            if (Number(bt.numSeeds) > 0) stats.add(`${bt.numSeeds} seeds`)
        }
    }
    const upSpeed = Number(bt?.uploadSpeed ?? 0)

    const [thumbFailed, setThumbFailed] = useState(false)
    const [plOpen, setPlOpen] = useState(false)
    const meta = d.downloadanything
    const showThumb = !!meta?.thumbnail && !thumbFailed
    const kind = bt
        ? { label: 'Torrent', Icon: Magnet }
        : d.stream
          ? { label: d.stream.protocol?.toUpperCase() || 'Stream', Icon: Play }
          : pl
            ? { label: 'Playlist', Icon: Play }
            : describeFile({
                  ext: name.includes('.') ? name.split('.').pop() : '',
              })
    const KindIcon = kind.Icon

    const indeterminate =
        (progress == null && d.status === 'active') ||
        d.status === 'postprocessing' ||
        bt?.state === 'downloadingMetadata'
    const showRail = !isComplete && !isSelecting

    return (
        <div
            className={`band group flex flex-col overflow-hidden ${
                selected ? 'border-border-secondary bg-surface-secondary' : ''
            }`}
            role="option"
            aria-selected={selected}
            tabIndex={0}
            data-state={state.label}
            onClick={(e) => {
                const target = e.target as HTMLElement
                if (target.closest('button, a, input, label, [role="button"]')) return
                onSelect?.(d.gid, e.shiftKey, e.metaKey || e.ctrlKey)
            }}
            onKeyDown={(e) => {
                if (e.key !== 'Enter' && e.key !== ' ') return
                if ((e.target as HTMLElement).closest('button, a, input, label, [role="button"]')) {
                    return
                }
                e.preventDefault()
                onSelect?.(d.gid, e.shiftKey, e.metaKey || e.ctrlKey)
            }}
        >
            <Disclosure isExpanded={plOpen} onExpandedChange={setPlOpen} className="flex flex-col">
                <div className="grid cursor-pointer grid-cols-[3rem_minmax(0,1fr)_auto] items-center gap-(--density-row-gap) px-(--density-row-px) py-(--density-row-py) sm:grid-cols-[var(--density-thumb-w)_minmax(0,1fr)_9rem_auto]">
                    <div className="relative flex h-8 w-12 shrink-0 items-center justify-center overflow-hidden rounded-sm border border-border bg-surface-secondary text-muted sm:h-(--density-thumb-h) sm:w-(--density-thumb-w)">
                        {showThumb ? (
                            <img
                                src={thumbUrl(meta?.thumbnail, meta?.referer)}
                                alt=""
                                referrerPolicy="no-referrer"
                                className="thumb-outline absolute inset-0 size-full object-contain"
                                onError={() => setThumbFailed(true)}
                            />
                        ) : (
                            <KindIcon width={16} height={16} aria-hidden="true" />
                        )}
                    </div>

                    <div className="flex min-w-0 flex-col gap-1">
                        <p
                            className="truncate text-body font-medium text-foreground"
                            title={d.files?.[0]?.path || d.downloadanything?.title || d.gid}
                        >
                            {name}
                        </p>
                        <div className="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-0.5 font-mono text-caption tabular-nums text-muted">
                            <span className="inline-flex shrink-0 sm:hidden">
                                <TaskStatusMark d={d} pendingAction={pendingAction} />
                            </span>
                            {quality && (
                                <>
                                    <span className="shrink-0 text-foreground-secondary">
                                        {quality}
                                    </span>
                                    {(isError && d.errorMessage) ||
                                    stats.size > 0 ||
                                    speed > 0 ||
                                    upSpeed > 0 ? (
                                        <Dot />
                                    ) : null}
                                </>
                            )}
                            {isError && d.errorMessage ? (
                                <span
                                    className="min-w-0 truncate text-danger-soft-foreground"
                                    title={d.errorMessage}
                                >
                                    {d.errorMessage}
                                </span>
                            ) : (
                                [...stats].map((s, i) => (
                                    <Fragment key={s}>
                                        {i > 0 && <Dot />}
                                        <span className="shrink-0 whitespace-nowrap">{s}</span>
                                    </Fragment>
                                ))
                            )}
                            {speed > 0 && (
                                <>
                                    {(stats.size > 0 || isError) && <Dot />}
                                    <span className="shrink-0 whitespace-nowrap text-info-soft-foreground">
                                        ↓ {fmtBytes(speed)}/s
                                    </span>
                                </>
                            )}
                            {upSpeed > 0 && (
                                <>
                                    <Dot />
                                    <span className="shrink-0 whitespace-nowrap text-(--state-postprocessing-fg)">
                                        ↑ {fmtBytes(upSpeed)}/s
                                    </span>
                                </>
                            )}
                        </div>
                        {showRail && (
                            <ProgressBar
                                aria-label={`${name} progress`}
                                value={progress != null ? Math.min(100, progress * 100) : 0}
                                isIndeterminate={indeterminate}
                                className={`${state.barClass} mt-1`}
                            >
                                <ProgressBar.Track>
                                    <ProgressBar.Fill />
                                </ProgressBar.Track>
                            </ProgressBar>
                        )}
                    </div>

                    <div className="hidden min-w-0 sm:flex sm:items-center">
                        <TaskStatusMark d={d} pendingAction={pendingAction} />
                    </div>

                    <div className="flex shrink-0 items-center gap-0.5">
                        {plItems.length > 0 && (
                            <Disclosure.Heading>
                                <Disclosure.Trigger
                                    aria-label="Show playlist items"
                                    className="button button--ghost button--sm button--icon-only"
                                >
                                    <Disclosure.Indicator>
                                        <ChevronDown width={14} height={14} />
                                    </Disclosure.Indicator>
                                </Disclosure.Trigger>
                            </Disclosure.Heading>
                        )}
                        {isSelecting && (d.files?.length ?? 0) > 1 && (
                            <IconBtn
                                label="Choose files to download"
                                variant="secondary"
                                isDisabled={disabled}
                                onPress={() => act(d.gid, 'selectFiles')}
                            >
                                <ListCheck width={14} height={14} />
                            </IconBtn>
                        )}
                        {isActive && (
                            <IconBtn
                                label="Pause"
                                isDisabled={disabled || isProcessing}
                                onPress={() => act(d.gid, 'pause')}
                            >
                                <Pause width={14} height={14} />
                            </IconBtn>
                        )}
                        {isPaused && (
                            <IconBtn
                                label="Resume"
                                isDisabled={disabled}
                                onPress={() => act(d.gid, 'resume')}
                            >
                                <Play width={14} height={14} />
                            </IconBtn>
                        )}
                        {isComplete && (
                            <IconBtn
                                label="Show in folder"
                                isDisabled={disabled}
                                onPress={() => act(d.gid, 'showFile')}
                            >
                                <FolderOpen width={14} height={14} />
                            </IconBtn>
                        )}
                        {isError && (
                            <IconBtn
                                label="Retry download"
                                isDisabled={disabled}
                                onPress={() => act(d.gid, 'retry')}
                            >
                                <ArrowRotateLeft width={14} height={14} />
                            </IconBtn>
                        )}
                        <IconBtn label="Details" onPress={() => act(d.gid, 'info')}>
                            <CircleInfo width={14} height={14} />
                        </IconBtn>
                        <IconBtn
                            label={isComplete ? 'Remove download' : 'Cancel and remove'}
                            danger
                            isDisabled={disabled || isProcessing}
                            onPress={() => onDelete?.(d.gid)}
                        >
                            <TrashBin width={14} height={14} />
                        </IconBtn>
                    </div>
                </div>

                {d.stream?.actionRequired && (
                    <div className="px-3 pb-3">
                        <StatusAlert status="warning">
                            <div className="flex flex-wrap items-center justify-between gap-3">
                                <span className="min-w-0 flex-1">
                                    {d.stream.actionRequired.message}
                                </span>
                                {d.stream.actionRequired.code === 'resume-incompatible' && (
                                    <Button
                                        size="sm"
                                        variant="secondary"
                                        className="shrink-0"
                                        isDisabled={disabled}
                                        onPress={() => act(d.gid, 'retry')}
                                    >
                                        Restart download
                                    </Button>
                                )}
                                {d.stream.actionRequired.code === 'inventory-changed' && (
                                    <span className="shrink-0 text-caption text-muted">
                                        Re-probe the source, then add the download again.
                                    </span>
                                )}
                            </div>
                        </StatusAlert>
                    </div>
                )}

                {plItems.length > 0 && (
                    <Disclosure.Content>
                        <Disclosure.Body className="px-3 pt-0 pb-3">
                            <PlaylistItemList items={plItems} />
                        </Disclosure.Body>
                    </Disclosure.Content>
                )}
            </Disclosure>
        </div>
    )
}

function PlaylistItemList({ items }: { items: PlaylistTaskItem[] }) {
    return (
        <ul className="density-compact surface-nested flex max-h-60 flex-col divide-y divide-separator/60 overflow-y-auto p-1.5">
            {items.map((it) => {
                const total = it.total ?? 0
                const downloaded = it.downloaded ?? 0
                const pct = total > 0 ? Math.min(100, (downloaded / total) * 100) : null
                const icon =
                    it.status === 'complete' ? (
                        <CircleCheck width={12} height={12} className="shrink-0 text-success" />
                    ) : it.status === 'error' ? (
                        <CircleXmark width={12} height={12} className="shrink-0 text-danger" />
                    ) : it.status === 'active' ? (
                        <CircleDashed width={12} height={12} className="shrink-0 text-info" />
                    ) : (
                        <CircleDashed width={12} height={12} className="shrink-0 text-muted" />
                    )
                const tail =
                    it.status === 'error' ? (
                        <span className="text-danger-soft-foreground">{it.error || 'failed'}</span>
                    ) : it.status === 'complete' ? (
                        total || downloaded ? (
                            <span>{fmtBytes(total || downloaded)}</span>
                        ) : null
                    ) : it.status === 'active' ? (
                        pct != null ? (
                            <span>{pct.toFixed(0)}%</span>
                        ) : (
                            <span>{fmtBytes(downloaded)}</span>
                        )
                    ) : downloaded > 0 ? (
                        <span>{fmtBytes(downloaded)}</span>
                    ) : (
                        <span className="text-muted">queued</span>
                    )
                return (
                    <li
                        key={it.index}
                        className="flex min-w-0 items-center gap-2.5 px-2 py-1.5"
                        title={
                            it.error ||
                            (it.status === 'complete' ? it.filename : '') ||
                            it.url ||
                            it.title
                        }
                    >
                        <span className="w-[3ch] shrink-0 text-right font-mono text-caption tabular-nums text-muted">
                            {it.index}
                        </span>
                        {icon}
                        <span className="min-w-0 flex-1 truncate text-meta text-foreground-secondary">
                            {it.title || it.url || `Item ${it.index}`}
                        </span>
                        {it.durationSecs ? (
                            <span className="shrink-0 font-mono text-caption tabular-nums text-muted">
                                {fmtDuration(it.durationSecs)}
                            </span>
                        ) : null}
                        <span className="shrink-0 font-mono text-caption tabular-nums text-muted">
                            {tail}
                        </span>
                    </li>
                )
            })}
        </ul>
    )
}
