/** The probe sheet: extraction results, format rows and the playlist picker.
 *
 *  Owns everything the user sees between "extract" and "download" — the page
 *  shell only tracks the jobs it hands over. */

import { ArrowDownToLine, ChevronDown, Gear, Play } from '@gravity-ui/icons'
import {
    Button,
    Checkbox,
    Disclosure,
    Modal,
    Radio,
    RadioGroup,
    Skeleton,
    Spinner,
    Tabs,
    toast,
} from '@heroui/react'
import { useEffect, useEffectEvent, useRef, useState } from 'react'
import { useDownloadSubmission } from '../download-submission'
import { fileNameFromUrl, safeFilename } from '../files'
import { describeFile } from '../filter'
import { errMsg, estBytes, fmtBytes, fmtDate, fmtDuration } from '../fmt'
import { refilterProbe, thumbUrl } from '../tauri'
import type {
    Category,
    DownloadReq,
    MediaItem,
    MediaLink,
    PageResult,
    ProbeFilterOptions,
    RequestBase,
    RequestContext,
    StreamInventory,
    StreamSelection,
    StreamTrack,
} from '../types'
import { useCategories } from '../use-categories'
import { useSelection } from '../use-selection'
import { CategorySelect } from './categories'
import { SelectAllButtons } from './select-all'
import { Choice, ToggleList, ToggleRow } from './settings-form'
import { StatusAlert } from './status-alert'
import { Tag } from './tag'
import { TorrentJobCard } from './torrent'

export type Job = {
    id: number
    input: string
    /** Captured request contexts from the extension push — replayed to the
     *  download so its requests carry the extractor's session. */
    contexts?: RequestContext[]
    /** The push's referer — private-tracker .torrent fetches need it. */
    referer?: string
    /** Picked .torrent file bytes (base64) — `input` is its filename. */
    torrent?: string
} & (
    | { state: 'running' }
    | { state: 'done'; result: PageResult }
    | { state: 'failed'; fatal: string }
    /** Magnet / .torrent input — handled by the torrent card, never probed. */
    | { state: 'torrent' }
    /** Non-media file URL — handled by the file card, never probed. */
    | { state: 'file' }
)

type DoneJob = Extract<Job, { state: 'done' }>

const VISIBLE_FORMATS = 6

type ProbeSelection = {
    item: MediaItem
    link: MediaLink
    page: string
    contexts?: RequestContext[]
    /** Which extractor produced the page — drives expired-URL reprobing. */
    extractor?: string
    /** Streaming pick — sent as the versioned stream request. */
    stream?: StreamSelection
}

const DEFAULT_PROBE_FILTERS: ProbeFilterOptions = {
    codecPriority: 'efficiency',
    renditionPriority: 'codec',
    minHeight: 360,
    dedupeRenditions: true,
    includeUnknownResolution: true,
}

const sameProbeFilters = (a: ProbeFilterOptions, b: ProbeFilterOptions) =>
    a.codecPriority === b.codecPriority &&
    a.renditionPriority === b.renditionPriority &&
    a.minHeight === b.minHeight &&
    a.dedupeRenditions === b.dedupeRenditions &&
    a.includeUnknownResolution === b.includeUnknownResolution

/** Rows a picker item visibly offers: stream renditions or direct rows. */
const itemRowCount = (item: MediaItem) =>
    item.stream ? (item.stream.tracks?.length ?? 0) : (item.formats?.length ?? 0)

/** Media the resolution floor hid out of the default view. Short clips are
 *  hard-dropped by policy and stay hidden; a zero-row item whose source
 *  inventory still carries video is recoverable by lifting the floor. */
const carriesFloorHiddenMedia = (item: MediaItem) => {
    if (item.durationSecs != null && item.durationSecs < 20) return false
    if (item.stream) {
        return (
            (item.stream.tracks?.length ?? 0) === 0 &&
            (item.stream.sourceTracks ?? []).some((t) => t.kind === 'video')
        )
    }
    return (
        (item.formats?.length ?? 0) === 0 &&
        (item.sourceFormats ?? []).some((row) => {
            const height = row.quality?.height ?? 0
            const width = row.quality?.width ?? 0
            const resolution = height > 0 && width > 0 ? Math.min(height, width) : height
            return (
                row.kind !== 'audio' &&
                resolution > 0 &&
                resolution < DEFAULT_PROBE_FILTERS.minHeight
            )
        })
    )
}

function ProbeFilterAccordion({
    value,
    busy,
    onChange,
}: {
    value: ProbeFilterOptions
    busy: boolean
    onChange: (value: ProbeFilterOptions) => void
}) {
    const set = <K extends keyof ProbeFilterOptions>(key: K, next: ProbeFilterOptions[K]) =>
        onChange({ ...value, [key]: next })
    return (
        <Disclosure className="density-compact w-full">
            <Disclosure.Heading>
                <Disclosure.Trigger className="flex h-8 w-full items-center gap-2 rounded-full border border-transparent px-3 text-meta font-medium text-muted transition-colors hover:border-border hover:bg-(--state-hover-bg) hover:text-foreground">
                    <Gear width={14} height={14} />
                    <span className="flex-1 text-left">Filtering</span>
                    {busy && <Spinner size="sm" />}
                    <Disclosure.Indicator>
                        <ChevronDown width={14} height={14} />
                    </Disclosure.Indicator>
                </Disclosure.Trigger>
            </Disclosure.Heading>
            <Disclosure.Content>
                <Disclosure.Body className="pt-2">
                    <div className="surface-panel flex flex-col gap-4 p-4">
                        <div className="grid gap-3 sm:grid-cols-2">
                            <Choice
                                label="Sort renditions by"
                                value={value.renditionPriority}
                                onChange={(v) =>
                                    set(
                                        'renditionPriority',
                                        v as ProbeFilterOptions['renditionPriority'],
                                    )
                                }
                                options={[
                                    ['codec', 'Best codec'],
                                    ['bitrate', 'Highest bitrate'],
                                ]}
                            />
                            <Choice
                                label="Codec priority"
                                value={value.codecPriority}
                                disabled={value.renditionPriority === 'bitrate'}
                                hint={
                                    value.renditionPriority === 'bitrate'
                                        ? 'Ignored while highest-bitrate sorting is active.'
                                        : undefined
                                }
                                onChange={(v) =>
                                    set('codecPriority', v as ProbeFilterOptions['codecPriority'])
                                }
                                options={[
                                    ['efficiency', 'AV1 · HEVC · VP9 · H264'],
                                    ['compatibility', 'H264 · HEVC · VP9 · AV1'],
                                ]}
                            />
                            <Choice
                                label="Resolution floor"
                                value={String(value.minHeight)}
                                onChange={(v) => set('minHeight', Number(v))}
                                options={[
                                    ['0', 'No floor'],
                                    ['360', '360p and up'],
                                    ['480', '480p and up'],
                                    ['720', '720p and up'],
                                    ['1080', '1080p and up'],
                                ]}
                            />
                        </div>
                        <ToggleList>
                            <ToggleRow
                                label="One row per resolution"
                                hint="Keep only the winning rendition inside each resolution, frame-rate and HDR slot."
                                selected={value.dedupeRenditions}
                                onChange={(v) => set('dedupeRenditions', v)}
                            />
                            <ToggleRow
                                label="Unknown-resolution rows"
                                hint="Show video rows whose resolution could not be proven from the page or probe metadata."
                                selected={value.includeUnknownResolution}
                                onChange={(v) => set('includeUnknownResolution', v)}
                            />
                        </ToggleList>
                    </div>
                </Disclosure.Body>
            </Disclosure.Content>
        </Disclosure>
    )
}

function buildReq({
    item,
    link,
    page,
    contexts,
    category,
    extractor,
    stream,
}: ProbeSelection & { category?: string }): DownloadReq {
    const referer = link.headers?.referer ?? page
    const base: RequestBase = {
        url: link.url,
        title: item.title,
        durationSecs: item.durationSecs,
        description: item.description,
        uploader: item.uploader,
        publishedAt: item.publishedAt,
        width: item.width,
        height: item.height,
        filenameHint: safeFilename(item.title ?? '') || undefined,
        referer,
        thumbnail: item.thumbnail,
        expectedSize:
            link.probedSize || item.expectedSize || estBytes(link, item.durationSecs) || undefined,
        createdAt: Math.floor(Date.now() / 1000),
        contexts,
        category: category || undefined,
    }
    const pageUrl = item.pageUrl || page
    if (stream) return { ...base, kind: 'stream', pageUrl, stream }
    const url = link.url
    const media = link.kind === 'stream' ? (link.protocol === 'dash' ? 'dash' : 'hls') : 'file'
    return {
        ...base,
        kind: 'page',
        url,
        media,
        pageUrl,
        probeUrl: link.pageUrl || item.pageUrl,
        extractor,
        reprId: link.reprId,
        subtitles: item.subtitles?.length ? item.subtitles : undefined,
        quality:
            link.kind === 'audio'
                ? { audioOnly: true }
                : link.quality?.height
                  ? { height: link.quality.height, bandwidth: link.quality.bandwidth }
                  : link.quality?.bandwidth
                    ? { bandwidth: link.quality.bandwidth }
                    : undefined,
    }
}

/** One probe job = one modal. The page shell stacks one ProbeModal per job,
 *  so parallel extractions each keep their own selections and result card. */
export function ProbeModal({ job, onClose }: { job: Job; onClose: () => void }) {
    const selections = useRef(new Map<string, ProbeSelection>())
    const cats = useCategories(true)
    const [cat, setCat] = useState('')
    const [probeFilters, setProbeFilters] = useState(DEFAULT_PROBE_FILTERS)
    const [refiltered, setRefiltered] = useState<{ key: string; items: MediaItem[] } | null>(null)
    const [refiltering, setRefiltering] = useState(false)
    const refilterRequest = useRef(0)
    const { busy, download, conflictDialog } = useDownloadSubmission({
        onAdded: onClose,
    })
    const baseItems = job.state === 'done' ? job.result.items : undefined
    const extractor = job.state === 'done' ? job.result.extractor : undefined
    const defaultFilters = sameProbeFilters(probeFilters, DEFAULT_PROBE_FILTERS)
    const filterKey = JSON.stringify(probeFilters)
    useEffect(() => {
        if (!baseItems || defaultFilters) return
        const request = ++refilterRequest.current
        refilterProbe(baseItems, extractor, probeFilters)
            .then((result) => {
                if (refilterRequest.current !== request) return
                selections.current.clear()
                setRefiltered({ key: filterKey, items: result.items ?? [] })
            })
            .catch((e) => {
                if (refilterRequest.current === request) {
                    toast.danger('Filtering failed', { description: errMsg(e) })
                }
            })
            .finally(() => {
                if (refilterRequest.current === request) setRefiltering(false)
            })
    }, [baseItems, defaultFilters, extractor, filterKey, probeFilters])
    const refilteredItems =
        !defaultFilters && refiltered?.key === filterKey ? refiltered.items : null
    const changeProbeFilters = (next: ProbeFilterOptions) => {
        setRefiltering(!sameProbeFilters(next, DEFAULT_PROBE_FILTERS))
        refilterRequest.current += 1
        setProbeFilters(next)
    }
    const displayJob: Job =
        job.state === 'done' && refilteredItems
            ? { ...job, result: { ...job.result, items: refilteredItems } }
            : job
    const probing = displayJob.state === 'running'
    const ready =
        displayJob.state === 'done'
            ? (displayJob.result.items ?? []).filter(
                  (i) => itemRowCount(i) > 0 && !i.stream?.support,
              ).length
            : 0
    const floorReveal =
        displayJob.state === 'done' &&
        ready === 0 &&
        !displayJob.result.error &&
        (displayJob.result.items ?? []).some(carriesFloorHiddenMedia)
    const hasPlaylist =
        displayJob.state === 'done' && (displayJob.result.playlist?.entries?.length ?? 0) > 0
    const hasStream =
        displayJob.state === 'done' && (displayJob.result.items ?? []).some((i) => i.stream)
    const playlistOnly =
        displayJob.state === 'done' && (displayJob.result.items?.length ?? 0) === 0 && hasPlaylist
    const failed =
        displayJob.state === 'failed' ||
        (displayJob.state === 'done' &&
            !!displayJob.result.error &&
            !displayJob.result.playlist &&
            (displayJob.result.items?.length ?? 0) === 0)
    // A done job with an error but still some results — partial failure.
    const partialFail = displayJob.state === 'done' && !!displayJob.result.error && !failed
    // An unsupported stream is a result with a reason, not a failed extraction.
    const unsupportedStream =
        displayJob.state === 'done' &&
        (displayJob.result.items ?? []).some((i) => i.stream?.support)
    const canFilter =
        job.state === 'done' &&
        (job.result.items ?? []).some(
            (i) => (i.formats?.length ?? 0) > 0 || (i.sourceFormats?.length ?? 0) > 0 || i.stream,
        )
    // The Playlist tab owns its submit row — the shared footer (it serves
    // item selections, which playlists don't produce) must hide while on it,
    // or the modal shows two download rows at once.
    const [plTab, setPlTab] = useState(false)
    const report = (itemKey: string, sel: ProbeSelection | null) => {
        if (sel)
            selections.current.set(itemKey, {
                ...sel,
                contexts: job.contexts,
                extractor: job.state === 'done' ? job.result.extractor : undefined,
            })
        else selections.current.delete(itemKey)
    }
    const downloadSelected = () => {
        const reqs = [...selections.current.values()].map((s) => buildReq({ ...s, category: cat }))
        if (reqs.length === 0) return
        void download(reqs)
    }
    return (
        <>
            <Modal.Backdrop isOpen onOpenChange={(o) => !o && onClose()}>
                <Modal.Container>
                    <Modal.Dialog className="sm:max-w-176">
                        <Modal.CloseTrigger />
                        <Modal.Header>
                            <Modal.Heading>
                                <span className="flex items-center gap-2.5">
                                    <span
                                        className={`size-2 rounded-full ${
                                            probing
                                                ? 'bg-info'
                                                : failed
                                                  ? 'bg-danger'
                                                  : partialFail
                                                    ? 'bg-warning'
                                                    : 'bg-success'
                                        }`}
                                    />
                                    {probing
                                        ? 'Finding media…'
                                        : failed
                                          ? 'Extraction failed'
                                          : job.state === 'torrent'
                                            ? 'Torrent'
                                            : job.state === 'file'
                                              ? 'File download'
                                              : playlistOnly
                                                ? 'Choose playlist items'
                                                : unsupportedStream && ready === 0
                                                  ? 'Stream not supported'
                                                  : ready > 0 || hasPlaylist
                                                    ? 'Choose a format'
                                                    : 'No media found'}
                                </span>
                            </Modal.Heading>
                            {!probing && (ready > 0 || playlistOnly) && (
                                <p className="text-pretty text-meta leading-relaxed text-muted">
                                    {playlistOnly
                                        ? 'Picked items download at the best available quality.'
                                        : hasStream
                                          ? 'The best video and audio tracks are picked automatically.'
                                          : 'The best available format is preselected for each item.'}
                                </p>
                            )}
                        </Modal.Header>
                        <Modal.Body className="flex max-h-[65vh] flex-col gap-5 overflow-y-auto">
                            <JobCard
                                job={displayJob}
                                cats={cats}
                                report={report}
                                floorReveal={floorReveal}
                                onRevealFloor={() =>
                                    changeProbeFilters({ ...probeFilters, minHeight: 0 })
                                }
                                onTabChange={(t) => setPlTab(t === 'playlist')}
                                onAdded={() => {
                                    if (ready === 0) onClose()
                                }}
                            />
                            {canFilter && (
                                <ProbeFilterAccordion
                                    value={probeFilters}
                                    busy={refiltering}
                                    onChange={changeProbeFilters}
                                />
                            )}
                        </Modal.Body>
                        {!probing && ready > 0 && !plTab && (
                            <Modal.Footer className="justify-between border-t border-separator pt-4">
                                <CategorySelect cats={cats} value={cat} onChange={setCat} />
                                <Button
                                    variant="primary"
                                    size="sm"
                                    className="gap-2"
                                    isDisabled={busy}
                                    onPress={() => void downloadSelected()}
                                >
                                    <ArrowDownToLine width={14} height={14} />
                                    Download
                                </Button>
                            </Modal.Footer>
                        )}
                    </Modal.Dialog>
                </Modal.Container>
            </Modal.Backdrop>
            {conflictDialog}
        </>
    )
}

function JobCard({
    job,
    cats,
    report,
    floorReveal,
    onRevealFloor,
    onAdded,
    onTabChange,
}: {
    job: Job
    cats: Category[]
    report?: (itemKey: string, sel: ProbeSelection | null) => void
    floorReveal?: boolean
    onRevealFloor?: () => void
    onAdded?: () => void
    onTabChange?: (tab: string) => void
}) {
    if (job.state === 'torrent') {
        return <TorrentJobCard job={job} cats={cats} onAdded={onAdded} />
    }
    if (job.state === 'file') {
        return <FileJobCard job={job} cats={cats} onAdded={onAdded} />
    }
    if (job.state === 'running') {
        return (
            <div className="rise-in flex flex-col gap-3 py-1">
                <div className="flex items-center gap-2.5">
                    <Spinner size="sm" />
                    <span className="min-w-0 flex-1 truncate font-mono text-meta text-muted">
                        {job.input}
                    </span>
                    <Tag>Finding media</Tag>
                </div>
                <div className="flex flex-col gap-2">
                    <Skeleton className="h-3.5 w-2/3 rounded-sm" />
                    <Skeleton className="h-3.5 w-1/2 rounded-sm" />
                </div>
            </div>
        )
    }
    if (job.state === 'failed') {
        return (
            <StatusAlert
                status="danger"
                title={<span className="font-mono text-meta font-normal">{job.input}</span>}
            >
                <span title={job.fatal}>{job.fatal}</span>
            </StatusAlert>
        )
    }
    return (
        <ResultCard
            job={job}
            cats={cats}
            report={report}
            floorReveal={floorReveal}
            onRevealFloor={onRevealFloor}
            onAdded={onAdded}
            onTabChange={onTabChange}
        />
    )
}

/** A non-media file URL — added straight to the queue as a `media:'file'`
 *  task (no probe, no postprocess), same shape as a Chrome-intercepted file. */
function FileJobCard({ job, cats, onAdded }: { job: Job; cats: Category[]; onAdded?: () => void }) {
    const [cat, setCat] = useState('')
    const { busy, download, conflictDialog } = useDownloadSubmission({
        successMessage: 'Download added',
        onAdded,
    })
    const name = fileNameFromUrl(job.input)
    const dot = name.lastIndexOf('.')
    const kind = describeFile({ ext: dot > 0 ? name.slice(dot + 1) : '' })

    return (
        <>
            <section className="rise-in flex flex-col gap-3">
                <div className="surface-panel flex flex-col gap-2 p-3.5">
                    <div className="flex items-center gap-2.5">
                        <kind.Icon width={14} height={14} className="shrink-0 text-muted" />
                        <span
                            className="min-w-0 flex-1 truncate text-body font-medium text-foreground"
                            title={job.input}
                        >
                            {name || job.input}
                        </span>
                        <Tag className="shrink-0">{kind.label}</Tag>
                    </div>
                    <p className="truncate font-mono text-caption text-muted" title={job.input}>
                        {job.input}
                    </p>
                </div>
                <div className="flex items-center justify-between gap-2 border-t border-separator pt-3">
                    <CategorySelect cats={cats} value={cat} onChange={setCat} />
                    <Button
                        size="sm"
                        variant="primary"
                        className="gap-1.5"
                        isDisabled={busy}
                        onPress={() =>
                            void download({
                                url: job.input,
                                kind: 'file',
                                media: 'file',
                                filename: name || undefined,
                                postprocess: false,
                                referer: job.referer,
                                contexts: job.contexts,
                                category: cat || undefined,
                                createdAt: Math.floor(Date.now() / 1000),
                            })
                        }
                    >
                        <ArrowDownToLine width={14} height={14} />
                        {busy ? 'Adding…' : 'Download'}
                    </Button>
                </div>
            </section>
            {conflictDialog}
        </>
    )
}

function ResultCard({
    job,
    cats,
    report,
    floorReveal,
    onRevealFloor,
    onAdded,
    onTabChange,
}: {
    job: DoneJob
    cats: Category[]
    report?: (itemKey: string, sel: ProbeSelection | null) => void
    floorReveal?: boolean
    onRevealFloor?: () => void
    onAdded?: () => void
    onTabChange?: (tab: string) => void
}) {
    const result = job.result
    const pl = result.playlist
    // Lives here, not in PlaylistPanel: the tab unmounts its panel, and a
    // user's picks must survive a look at the Video tab.
    const indices = (pl?.entries ?? []).map((e) => e.index)
    const selection = useSelection(indices, () => new Set(indices))
    // Zero-row items only carry floor-hidden media for the reveal refilter —
    // rendering them would stack empty cards under the empty state.
    const visibleItems = (result.items ?? [])
        .map((item, i) => ({ item, i }))
        .filter(({ item }) => itemRowCount(item) > 0)
    const mediaItems = (
        <>
            {visibleItems.map(({ item, i }, pos) => (
                <div key={item.id} className={pos > 0 ? 'mt-3' : ''}>
                    <ItemSection
                        item={item}
                        extractor={result.extractor}
                        onSelected={(link, stream) =>
                            report?.(
                                String(i),
                                link
                                    ? {
                                          item,
                                          link,
                                          page: result.finalUrl ?? result.input,
                                          stream,
                                      }
                                    : null,
                            )
                        }
                    />
                </div>
            ))}
        </>
    )
    return (
        <div className="rise-in flex flex-col gap-3">
            {result.error && (
                <StatusAlert
                    status={result.errorCode === 4 ? 'warning' : 'danger'}
                    title="Couldn't extract this URL"
                >
                    <span title={result.error}>{result.error}</span>
                </StatusAlert>
            )}
            {pl ? (
                <Tabs
                    defaultSelectedKey={visibleItems.length > 0 ? 'video' : 'playlist'}
                    onSelectionChange={(k) => onTabChange?.(String(k))}
                    className="flex flex-col gap-3"
                >
                    <Tabs.List aria-label="Result type" className="capsule w-fit min-w-0">
                        {visibleItems.length > 0 && (
                            <Tabs.Tab
                                id="video"
                                className="h-7 w-auto gap-2 px-2.5 text-meta font-medium"
                            >
                                Video {visibleItems.length}
                                <Tabs.Indicator />
                            </Tabs.Tab>
                        )}
                        <Tabs.Tab
                            id="playlist"
                            className="h-7 w-auto gap-2 px-2.5 text-meta font-medium"
                        >
                            Playlist{pl.count ? ` ${pl.count}` : ''}
                            <Tabs.Indicator />
                        </Tabs.Tab>
                    </Tabs.List>
                    {visibleItems.length > 0 && (
                        <Tabs.Panel id="video" className="mt-0 flex flex-col p-0 outline-none">
                            {mediaItems}
                        </Tabs.Panel>
                    )}
                    <Tabs.Panel id="playlist" className="mt-0 p-0 outline-none">
                        <PlaylistPanel
                            job={job}
                            cats={cats}
                            playlist={pl}
                            selection={selection}
                            onAdded={onAdded}
                        />
                    </Tabs.Panel>
                </Tabs>
            ) : (
                <>
                    {visibleItems.length === 0 &&
                        !result.error &&
                        (floorReveal ? (
                            <div className="flex flex-col items-center gap-3 py-6">
                                <p className="text-center text-meta text-muted">
                                    Only media below 360p was found on this page.
                                </p>
                                <Button size="sm" variant="primary" onPress={onRevealFloor}>
                                    Show below 360p
                                </Button>
                            </div>
                        ) : (
                            <p className="py-6 text-center text-meta text-muted">
                                No media found on this page.
                            </p>
                        ))}
                    {mediaItems}
                </>
            )}
        </div>
    )
}

/** Playlist tab: checkbox-picked entries submitted as ONE task — the
 *  backend downloads the picked indices at the best available quality
 *  into <out>/<playlist title>/. */
function PlaylistPanel({
    job,
    cats,
    playlist,
    selection,
    onAdded,
}: {
    job: DoneJob
    cats: Category[]
    playlist: NonNullable<PageResult['playlist']>
    selection: ReturnType<typeof useSelection>
    onAdded?: () => void
}) {
    const entries = playlist.entries ?? []
    const { picked, toggle, setAll } = selection
    const [cat, setCat] = useState('')
    const plUrl = playlist.url || job.input
    const pickedItems = entries
        .filter((e) => picked.has(e.index))
        .map((e) => ({
            index: e.index,
            id: e.id,
            url: e.url,
            title: e.title,
            ieKey: e.ieKey,
            thumbnail: e.thumbnail,
            durationSecs: e.durationSecs,
        }))
    const { busy, download, conflictDialog } = useDownloadSubmission({
        successMessage: 'Playlist added',
        successDescription: `${pickedItems.length} item${pickedItems.length === 1 ? '' : 's'} → ${playlist.title || plUrl}`,
        onAdded,
    })

    const request = (): DownloadReq => ({
        kind: 'playlist',
        url: plUrl,
        title: playlist.title,
        referer: job.referer,
        thumbnail: pickedItems[0]?.thumbnail,
        contexts: job.contexts,
        category: cat || undefined,
        createdAt: Math.floor(Date.now() / 1000),
        playlist: {
            title: playlist.title,
            url: plUrl,
            count: playlist.count,
            items: pickedItems,
        },
    })

    return (
        <section className="density-compact flex flex-col gap-3">
            <div className="flex min-w-0 items-center gap-2.5">
                <span
                    className="min-w-0 flex-1 truncate text-body font-medium text-foreground"
                    title={playlist.title}
                >
                    {playlist.title || 'Playlist'}
                </span>
                <Tag className="shrink-0">
                    {entries.length} item{entries.length === 1 ? '' : 's'}
                </Tag>
                <SelectAllButtons onAll={setAll} />
            </div>
            <ul className="surface-panel flex max-h-72 flex-col gap-0.5 overflow-y-auto overscroll-contain p-1.5">
                {entries.map((e) => (
                    <li key={e.index} className="min-w-0">
                        <Checkbox
                            isSelected={picked.has(e.index)}
                            onChange={() => toggle(e.index)}
                            className="w-full rounded-md px-2 py-1.5 transition-colors hover:bg-(--state-hover-bg)"
                        >
                            <Checkbox.Content className="flex w-full min-w-0 items-center gap-2.5">
                                <Checkbox.Control className="shrink-0">
                                    <Checkbox.Indicator />
                                </Checkbox.Control>
                                <span className="w-[3ch] shrink-0 text-right font-mono text-caption tabular-nums text-muted">
                                    {e.index}
                                </span>
                                {e.thumbnail ? (
                                    <img
                                        src={thumbUrl(e.thumbnail, playlist.url || job.input)}
                                        alt=""
                                        referrerPolicy="no-referrer"
                                        className="thumb-outline h-6 w-10 shrink-0 rounded-xs object-cover"
                                        loading="lazy"
                                        onError={(ev) => {
                                            ev.currentTarget.style.display = 'none'
                                        }}
                                    />
                                ) : (
                                    <div className="flex h-6 w-10 shrink-0 items-center justify-center rounded-xs border border-separator bg-surface-secondary text-muted">
                                        <Play width={10} height={10} />
                                    </div>
                                )}
                                <span
                                    className="min-w-0 flex-1 truncate text-meta text-foreground"
                                    title={e.title || e.url}
                                >
                                    {e.title || e.url || `Item ${e.index}`}
                                </span>
                                {e.durationSecs != null && (
                                    <span className="shrink-0 font-mono text-caption tabular-nums text-muted">
                                        {fmtDuration(e.durationSecs)}
                                    </span>
                                )}
                            </Checkbox.Content>
                        </Checkbox>
                    </li>
                ))}
            </ul>
            <div className="flex items-center justify-between gap-2 pt-1">
                <div className="flex min-w-0 items-center gap-2">
                    <CategorySelect cats={cats} value={cat} onChange={setCat} />
                </div>
                <Button
                    size="sm"
                    variant="primary"
                    className="gap-1.5"
                    isDisabled={busy || picked.size === 0}
                    onPress={() => void download(request())}
                >
                    <ArrowDownToLine width={14} height={14} />
                    {busy
                        ? 'Adding…'
                        : `Download ${picked.size} item${picked.size === 1 ? '' : 's'}`}
                </Button>
            </div>
            {conflictDialog}
        </section>
    )
}

const rowKey = (l?: MediaLink) => (l ? `${l.url}|${l.reprId ?? ''}` : '')

function ItemSection({
    item,
    extractor,
    onSelected,
}: {
    item: MediaItem
    extractor?: string
    onSelected?: (link: MediaLink | null, stream?: StreamSelection) => void
}) {
    const [expanded, setExpanded] = useState(false)
    const formatsList = item.formats ?? []
    const [selection, setSel] = useState(() => rowKey(formatsList[0]))
    const sel = formatsList.some((f) => rowKey(f) === selection)
        ? selection
        : rowKey(formatsList[0])
    const reportSelection = useEffectEvent((link: MediaLink | null, stream?: StreamSelection) =>
        onSelected?.(link, stream),
    )
    useEffect(() => {
        if (item.stream) return
        reportSelection(formatsList.find((f) => rowKey(f) === sel) ?? null)
    }, [sel, formatsList, item.stream])
    const formats = expanded ? formatsList : formatsList.slice(0, VISIBLE_FORMATS)
    const hidden = formatsList.length - VISIBLE_FORMATS
    const subtitleLangs = [
        ...new Set((item.subtitles ?? []).flatMap((t) => (t.lang ? [t.lang] : []))),
    ]
    const subtitleTag = item.stream
        ? `${(item.stream.protocol ?? 'stream').toUpperCase()} · ${item.stream.tracks?.length ?? 0} track${
              (item.stream.tracks?.length ?? 0) === 1 ? '' : 's'
          }`
        : subtitleLangs.length
          ? `CC ${subtitleLangs.join(', ')}`
          : item.subtitles?.length
            ? 'CC'
            : ''

    const metaParts = [
        item.durationSecs != null ? fmtDuration(item.durationSecs) : '',
        item.width != null && item.height != null ? `${item.width}×${item.height}` : '',
        item.expectedSize != null ? `~${fmtBytes(item.expectedSize)}` : '',
        item.uploader || '',
        item.publishedAt != null ? fmtDate(item.publishedAt) : '',
        subtitleTag,
        extractor || '',
    ].filter(Boolean)

    return (
        <section className="surface-panel flex flex-col gap-3 p-4">
            <div className="flex gap-3">
                {item.thumbnail ? (
                    <img
                        src={thumbUrl(item.thumbnail, item.pageUrl)}
                        alt=""
                        referrerPolicy="no-referrer"
                        className="thumb-outline mt-0.5 h-10 w-16 shrink-0 rounded-sm object-cover"
                        loading="lazy"
                        onError={(e) => {
                            e.currentTarget.style.display = 'none'
                        }}
                    />
                ) : (
                    <div className="surface-nested mt-0.5 flex h-10 w-16 shrink-0 items-center justify-center rounded-sm text-muted">
                        <Play width={14} height={14} />
                    </div>
                )}
                <div className="flex min-w-0 flex-1 flex-col gap-1">
                    <p className="text-balance text-body font-medium text-foreground">
                        {item.title ?? (item.id === 'page' ? 'Page media' : item.id)}
                    </p>
                    {metaParts.length > 0 && (
                        <p
                            className="truncate font-mono text-caption tabular-nums text-muted"
                            title={metaParts.join(' · ')}
                        >
                            {metaParts.join(' · ')}
                        </p>
                    )}
                    {item.description && (
                        <p className="line-clamp-2 text-meta text-muted" title={item.description}>
                            {item.description}
                        </p>
                    )}
                </div>
            </div>
            {item.stream ? (
                <AutoStream
                    key={item.stream.revision}
                    inventory={item.stream}
                    durSecs={item.stream.durationSecs ?? item.durationSecs}
                    onChange={(stream) =>
                        onSelected?.((item.formats ?? [])[0] ?? null, stream ?? undefined)
                    }
                />
            ) : formatsList.length > 0 ? (
                <RadioGroup
                    aria-label="Format selection"
                    className="density-compact flex flex-col gap-1"
                    value={sel}
                    onChange={(k) => setSel(String(k))}
                >
                    {formats.map((l) => (
                        <FormatRow key={rowKey(l)} link={l} durSecs={item.durationSecs} />
                    ))}
                </RadioGroup>
            ) : (
                <p className="px-1 pb-1.5 text-meta text-muted">No downloadable formats found.</p>
            )}
            {!item.stream && hidden > 0 && (
                <button
                    type="button"
                    onClick={() => setExpanded((e) => !e)}
                    className="flex h-8 w-fit items-center gap-1.5 rounded-full px-3 text-meta font-medium text-muted transition-colors hover:bg-(--state-hover-bg) hover:text-foreground"
                >
                    <ChevronDown
                        width={13}
                        height={13}
                        className={`transition-transform duration-150 ${
                            expanded ? 'rotate-180' : ''
                        }`}
                    />
                    {expanded
                        ? 'Show fewer'
                        : `Show ${hidden} more format${hidden === 1 ? '' : 's'}`}
                </button>
            )}
        </section>
    )
}

function trackLabel(t: StreamTrack): string {
    if (t.kind === 'video') return t.height ? `${t.height}p` : t.name || 'Video'
    return t.name || t.language || (t.kind === 'audio' ? 'Audio' : 'Subtitle')
}

function fpsText(value?: number): string {
    return value ? `${Number(value.toFixed(2))}fps` : ''
}

function trackDetail(t: StreamTrack): string {
    if (t.kind === 'video') {
        return [
            t.codecs?.split(',')[0]?.trim(),
            fpsText(t.frameRate),
            t.dynamicRange && !/^sdr$/i.test(t.dynamicRange) ? t.dynamicRange : '',
            t.note && !t.note.includes('muxed') ? t.note : '',
        ]
            .filter(Boolean)
            .join(' · ')
    }
    return [
        t.language,
        t.channels ? `${t.channels}ch` : '',
        t.role,
        t.group ? `group ${t.group}` : '',
        t.forced ? 'forced' : '',
        t.kind === 'subtitle' && t.segmented ? 'segmented' : '',
    ]
        .filter(Boolean)
        .join(' · ')
}

/** Bandwidth×duration byte estimate — the same `~` number format rows show
 *  when no probed size exists. null when either input is unknown. */
function trackSize(t: StreamTrack, durSecs?: number): string | null {
    const bw = t.averageBandwidth ?? t.bandwidth
    return bw != null && durSecs != null ? `~${fmtBytes(Math.round((bw * durSecs) / 8))}` : null
}

/** I-frame playlists carry the same declared resolution as the main variant,
 *  so they must never win the default pick. */
const isIframe = (t: StreamTrack) => !!t.iframe

/** One selectable video resolution inside a stream inventory. */
function StreamFormatRow({ track, durSecs }: { track: StreamTrack; durSecs?: number }) {
    const detail = trackDetail(track)
    const size = trackSize(track, durSecs)
    return (
        <Radio
            value={track.id}
            className="mt-0! min-w-0 flex-1 cursor-pointer rounded-md border border-transparent px-3 py-2 transition-colors not-data-selected:hover:border-border not-data-selected:hover:bg-(--state-hover-bg) data-selected:border-border-secondary data-selected:bg-surface-secondary"
        >
            <Radio.Content className="grid w-full grid-cols-[auto_minmax(4.5rem,auto)_minmax(0,1fr)_auto] items-center gap-3">
                <Radio.Control className="shrink-0">
                    <Radio.Indicator />
                </Radio.Control>
                <span className="shrink-0 font-mono text-meta font-medium tabular-nums text-foreground">
                    {trackLabel(track)}
                </span>
                <span className="min-w-0 truncate font-mono text-caption text-muted" title={detail}>
                    {detail || (track.muxed ? 'muxed A/V' : 'video-only')}
                </span>
                {size ? (
                    <span className="w-[8ch] shrink-0 text-right font-mono text-caption tabular-nums text-foreground-secondary">
                        {size}
                    </span>
                ) : (
                    <span />
                )}
            </Radio.Content>
        </Radio>
    )
}

/** Automatic best-track pick for one HLS/DASH asset — every selectable video
 *  resolution is listed in backend quality order, the first non-iframe one is
 *  selected by default, and the group-matched audio is paired automatically. */
function AutoStream({
    inventory,
    durSecs,
    onChange,
}: {
    inventory: StreamInventory
    durSecs?: number
    onChange: (sel: StreamSelection | null) => void
}) {
    const allTracks = inventory.tracks ?? []
    const videoTracks = allTracks.filter(
        (t) => t.kind === 'video' && (t.availability === 'listed' || t.availability === 'verified'),
    )
    const audioTracks = allTracks.filter(
        (t) => t.kind === 'audio' && (t.availability === 'listed' || t.availability === 'verified'),
    )
    const unavailable = allTracks.length
        ? allTracks.filter((t) => t.availability !== 'listed' && t.availability !== 'verified')
              .length
        : 0
    const selectableVideos = videoTracks.filter((t) => !isIframe(t))
    const bestVideo = selectableVideos[0]
    const [selectedVideoId, setSelectedVideoId] = useState<string | null>(null)
    const selectedVideo =
        (selectedVideoId ? selectableVideos.find((t) => t.id === selectedVideoId) : undefined) ??
        bestVideo
    const muxed = !!selectedVideo?.muxed
    // An audio rendition from another group cannot be muxed with this video.
    const eligibleAudio = selectedVideo?.group
        ? audioTracks.filter((t) => !t.group || t.group === selectedVideo.group)
        : audioTracks
    // One audio per task: the aria2 media leg pins a single track. Backend
    // ordering already places the relevant default/best rendition first.
    const defaultAudio = eligibleAudio[0]
    const audioId = muxed ? '' : (defaultAudio?.id ?? '')
    const blocked =
        !!inventory.support || inventory.protection === 'unsupported' || inventory.live === true
    const audioMismatch =
        !!selectedVideo && !muxed && audioTracks.length > 0 && eligibleAudio.length === 0
    const needsAudio = !!selectedVideo && !muxed && audioTracks.length > 0 && !audioId
    const valid =
        !blocked && (videoTracks.length === 0 ? !!audioId : !!selectedVideo && !needsAudio)
    const report = useEffectEvent((sel: StreamSelection | null) => onChange(sel))
    useEffect(() => {
        if (!valid) {
            report(null)
            return
        }
        report({
            sourceId: inventory.sourceId,
            inventoryRevision: inventory.revision,
            videoTrackId: selectedVideo?.id,
            audioTrackIds: muxed || !audioId ? [] : [audioId],
            subtitleTrackIds: [],
        })
    }, [audioId, inventory, muxed, selectedVideo, valid])

    if (blocked) {
        return (
            <StatusAlert status="warning" className="mb-1">
                {inventory.support ||
                    (inventory.live
                        ? 'Live or unclosed playlists are not supported.'
                        : inventory.protection === 'unsupported'
                          ? 'This stream is protected.'
                          : 'This stream is not supported.')}
            </StatusAlert>
        )
    }

    const picked = selectedVideo ?? defaultAudio
    const size = picked ? trackSize(picked, durSecs) : null
    const audioSize = !muxed && defaultAudio ? trackSize(defaultAudio, durSecs) : null
    const detail = [
        selectedVideo ? trackDetail(selectedVideo) : '',
        !muxed && defaultAudio && selectedVideo
            ? `+ ${trackLabel(defaultAudio)}${trackDetail(defaultAudio) ? ` ${trackDetail(defaultAudio)}` : ''}`
            : '',
        muxed ? 'audio included' : '',
    ]
        .filter(Boolean)
        .join(' · ')

    return (
        <div className="density-compact flex flex-col gap-2">
            {selectableVideos.length > 0 ? (
                <RadioGroup
                    aria-label="Resolution selection"
                    className="flex flex-col gap-1"
                    value={selectedVideo?.id ?? ''}
                    onChange={(k) => setSelectedVideoId(String(k))}
                >
                    {selectableVideos.map((track) => (
                        <StreamFormatRow key={track.id} track={track} durSecs={durSecs} />
                    ))}
                </RadioGroup>
            ) : (
                picked && (
                    <div className="flex items-center gap-3 rounded-md border border-border-secondary bg-surface-secondary px-3 py-2">
                        <span className="shrink-0 font-mono text-meta font-medium text-foreground">
                            {trackLabel(picked)}
                        </span>
                        <span
                            className="min-w-0 flex-1 truncate font-mono text-caption text-muted"
                            title={detail}
                        >
                            {detail || 'Best available'}
                        </span>
                        {size && (
                            <span className="w-[8ch] shrink-0 text-right font-mono text-caption tabular-nums text-foreground-secondary">
                                {size}
                            </span>
                        )}
                    </div>
                )
            )}
            {!muxed && selectedVideo && defaultAudio && (
                <div className="flex items-center gap-3 px-3 pt-1 text-caption text-muted">
                    <span className="shrink-0 font-medium text-foreground-secondary">Audio</span>
                    <span className="min-w-0 flex-1 truncate font-mono">
                        {trackLabel(defaultAudio)}
                        {trackDetail(defaultAudio) ? ` · ${trackDetail(defaultAudio)}` : ''}
                    </span>
                    {audioSize && (
                        <span className="w-[8ch] shrink-0 text-right font-mono tabular-nums">
                            {audioSize}
                        </span>
                    )}
                </div>
            )}
            {audioMismatch && (
                <p className="px-1 text-caption text-muted">
                    No audio rendition belongs to this video&apos;s group.
                </p>
            )}
            {(inventory.warnings ?? []).map((w) => (
                <p key={w} className="px-1 text-caption text-muted">
                    {w}
                </p>
            ))}
            {unavailable > 0 && (
                <p className="px-1 text-caption text-muted">
                    {unavailable} unavailable track{unavailable === 1 ? '' : 's'} omitted.
                </p>
            )}
        </div>
    )
}

function FormatRow({ link, durSecs }: { link: MediaLink; durSecs?: number }) {
    const q = link.quality
    const [now] = useState(() => Date.now() / 1000)
    const expIn = link.expiresAt != null ? link.expiresAt - now : null
    const rawLabel = q?.label && !/unknown/i.test(q.label) ? q.label : ''
    const hp = q?.height != null ? `${q.height}p` : ''
    // A note restating the height ("1080p") adds nothing; one extending it
    // ("1080p Premium") is the row's name; anything else rides alongside.
    const label = hp
        ? !rawLabel || rawLabel.toLowerCase() === hp.toLowerCase()
            ? hp
            : rawLabel.toLowerCase().startsWith(hp.toLowerCase())
              ? rawLabel
              : `${hp} · ${rawLabel}`
        : rawLabel ||
          (link.kind === 'audio' ? 'Audio' : link.kind === 'stream' ? 'Stream' : 'Video')
    const container = link.container?.split('-')[0]
    const codec = link.codecs?.split('.')[0]
    const fps = fpsText(q?.fps)
    const hdr = q?.hdr && !/^sdr$/i.test(q.hdr) ? q.hdr : ''
    const channels = q?.channels ? `${q.channels}ch` : ''
    const detail = [link.protocol?.toUpperCase() || link.kind, container, codec, fps, hdr, channels]
        .filter(Boolean)
        .join(' · ')
    const est = estBytes(link, durSecs)
    const size =
        link.probedSize != null ? fmtBytes(link.probedSize)
            : est != null
              ? `~${fmtBytes(est)}`
              : null
    const expiring = expIn != null && expIn < 900
    return (
        <Radio
            value={rowKey(link)}
            className="mt-0! min-w-0 flex-1 cursor-pointer rounded-md border border-transparent px-3 py-2 transition-colors not-data-selected:hover:border-border not-data-selected:hover:bg-(--state-hover-bg) data-selected:border-border-secondary data-selected:bg-surface-secondary"
        >
            <Radio.Content className="grid w-full grid-cols-[auto_minmax(4.5rem,auto)_minmax(0,1fr)_auto_auto] items-center gap-3">
                <Radio.Control className="shrink-0">
                    <Radio.Indicator />
                </Radio.Control>
                <span className="shrink-0 font-mono text-meta font-medium tabular-nums text-foreground">
                    {label}
                </span>
                <span className="min-w-0 truncate font-mono text-caption text-muted" title={detail}>
                    {detail}
                </span>
                {expiring ? (
                    <span
                        className={`shrink-0 font-mono text-caption tabular-nums ${
                            expIn <= 0
                                ? 'text-danger-soft-foreground'
                                : 'text-warning-soft-foreground'
                        }`}
                        title="Link expiry — re-extract when it passes"
                    >
                        {expIn <= 0
                            ? 'expired'
                            : `exp ${expIn < 3600 ? `${Math.ceil(expIn / 60)}m` : `${(expIn / 3600).toFixed(1)}h`}`}
                    </span>
                ) : (
                    <span />
                )}
                {size ? (
                    <span className="w-[8ch] shrink-0 text-right font-mono text-caption tabular-nums text-foreground-secondary">
                        {size}
                    </span>
                ) : (
                    <span />
                )}
            </Radio.Content>
        </Radio>
    )
}
