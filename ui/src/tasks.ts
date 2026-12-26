import { fmtEta } from './fmt'
import { isDoneStatus, isLiveStatus } from './status'
import type { DownloadInfo, DownloadsSnapshot } from './types'

/** A failed task — one answer for the badge,
 *  the controls and the Failed filter. */
export function isFailed(d: DownloadInfo): boolean {
    return d.status === 'error'
}

/** The merged task list — `removed` entries are ghosts the engine keeps
 *  reporting until purge; hide them everywhere. */
export function tasksFor(snap: DownloadsSnapshot): DownloadInfo[] {
    return [...snap.active, ...snap.waiting, ...snap.stopped].filter((d) => d.status !== 'removed')
}

export function taskName(d: DownloadInfo): string {
    const p = d.files?.[0]?.path
    const base = p?.split(/[\\/]/).pop()
    return (
        d.bittorrent?.name ||
        d.playlist?.title ||
        d.downloadanything?.title ||
        base ||
        d.downloadanything?.filename ||
        d.downloadanything?.filenameHint ||
        d.gid
    )
}

/** Byte total shown in task rows — zero means the size is not known yet. */
export function taskTotalBytes(d: DownloadInfo): number {
    const total = Number(d.totalLength ?? 0)
    return Number.isFinite(total) && total > 0 ? total : 0
}

/** 0..1 progress for a task. Playlist tasks count items (their byte total
 *  only covers started items); fragment downloads count segments; the rest
 *  use bytes. Pausing resets in-flight items to waiting, so a paused
 *  playlist rides the persisted byte counters instead of item counts. */
export function taskProgress(d: DownloadInfo): number | null {
    const pl = d.playlist?.items
    if (pl && pl.length > 0 && d.status !== 'paused') {
        const live = pl.some((i) => i.status === 'complete' || i.status === 'active')
        if (live) {
            let done = 0
            for (const it of pl) {
                const total = it.total ?? 0
                if (it.status === 'complete') done += 1
                else if (it.status === 'active' && total > 0)
                    done += Math.min(1, (it.downloaded ?? 0) / total)
            }
            return done / pl.length
        }
    }
    const frags = d.fragments
    if (frags) return frags.total > 0 ? frags.done / frags.total : null
    const total = Number(d.totalLength ?? 0)
    const done = Number(d.completedLength ?? 0)
    return total > 0 ? done / total : null
}

/** Remaining time — bytes for plain tasks, average segment size × remaining
 *  segments for fragment downloads. Playlist ETA is item-rate, not bytes. */
export function taskEta(d: DownloadInfo): string | null {
    const speed = Number(d.downloadSpeed ?? 0)
    if (speed <= 0 || d.playlist?.items?.length) return null
    const done = Number(d.completedLength ?? 0)
    const frags = d.fragments
    if (frags && frags.total > 0 && frags.done > 0 && done > 0) {
        const remaining = (done / frags.done) * (frags.total - frags.done)
        return fmtEta(0, Math.ceil(remaining), speed)
    }
    return fmtEta(done, Number(d.totalLength ?? 0), speed)
}

/** How one task presents: label, tone and whether it wants attention. */
export type TaskState = {
    label: string
    tone: string
    barClass: string
    attention: boolean
    error?: boolean
}

export function taskState(d: DownloadInfo): TaskState {
    if (isFailed(d)) {
        return {
            label: 'Error',
            tone: 'var(--state-error)',
            barClass: 'progress-bar--error',
            attention: true,
            error: true,
        }
    }
    if (d.status === 'seeding') {
        return {
            label: 'Seeding',
            tone: 'var(--state-postprocessing)',
            barClass: 'progress-bar--postprocessing',
            attention: true,
        }
    }
    if (d.status === 'selecting') {
        return {
            label: 'Choose files',
            tone: 'var(--state-paused)',
            barClass: 'progress-bar--paused',
            attention: true,
        }
    }
    if (d.status === 'postprocessing') {
        return {
            label: d.phase || d.stream?.phase || 'Processing',
            tone: 'var(--state-postprocessing)',
            barClass: 'progress-bar--postprocessing',
            attention: true,
        }
    }
    if (d.status === 'paused') {
        const action = d.stream?.actionRequired
        return {
            label: action ? 'Action needed' : 'Paused',
            tone: 'var(--state-paused)',
            barClass: 'progress-bar--paused',
            attention: true,
        }
    }
    if (d.status === 'active') {
        return {
            label: d.phase || d.stream?.phase || 'Downloading',
            tone: 'var(--state-downloading)',
            barClass: 'progress-bar--downloading',
            attention: true,
        }
    }
    if (d.status === 'complete') {
        return {
            label: 'Completed',
            tone: 'var(--state-complete)',
            barClass: 'progress-bar--complete',
            attention: false,
        }
    }
    if (d.status === 'waiting') {
        return {
            label: d.phase || 'Queued',
            tone: 'var(--state-queued)',
            barClass: 'progress-bar--queued',
            attention: false,
        }
    }
    return {
        label: d.status || 'Unknown',
        tone: 'var(--state-queued)',
        barClass: 'progress-bar--queued',
        attention: false,
    }
}

/** Which controls a row offers. One answer for the list, the drawer and the
 *  filter sets — a task cannot look running in one place and paused in
 *  another. */
export function taskFlags(d: DownloadInfo) {
    const selecting = d.status === 'selecting'
    return {
        done: isDoneStatus(d.status),
        paused: d.status === 'paused',
        error: isFailed(d),
        selecting,
        // The picker-parked state is reported separately, so it stays out of the
        // running treatment even though the shared set includes it.
        active: isLiveStatus(d.status) && !selecting,
        processing: d.status === 'postprocessing',
    }
}
