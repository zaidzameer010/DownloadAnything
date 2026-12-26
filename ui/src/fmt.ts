/** Number and duration formatting. Task semantics live in `tasks.ts`, file
 *  and torrent helpers in `files.ts` / `torrents.ts`. */

import type { MediaLink } from './types'

/** Bandwidth×duration byte estimate — the ~ size the format rows show when
 *  no probedSize exists; seeds expectedSize so stream tasks can show the
 *  same number. null when either input is unknown. */
export function estBytes(link: MediaLink, durSecs?: number): number | null {
    const bw = link.quality?.bandwidth
    return bw != null && durSecs != null ? Math.round((bw * durSecs) / 8) : null
}

export function fmtBytes(n: number): string {
    if (!Number.isFinite(n) || n <= 0) return '0 B'
    // Decimal units — matches Finder/most tools (11.78MB shows as 11.8 MB).
    const units = ['B', 'KB', 'MB', 'GB', 'TB']
    let i = 0
    while (n >= 1000 && i < units.length - 1) {
        n /= 1000
        i++
    }
    // Rounding can land on the next unit — 999.95 KB must print "1.0 MB",
    // never "1000 KB".
    if (n >= 999.5 && i < units.length - 1) {
        n /= 1000
        i++
    }
    return `${n >= 100 ? n.toFixed(0) : n.toFixed(1)} ${units[i]}`
}

/** Tight rate format for the icon badge/overlay — "2.1M" / "300K" / "45B". */
export function fmtBytesCompact(n: number): string {
    if (!Number.isFinite(n) || n <= 0) return '0B'
    const units = ['B', 'K', 'M', 'G', 'T']
    let i = 0
    while (n >= 1000 && i < units.length - 1) {
        n /= 1000
        i++
    }
    // Same rollover guard as fmtBytes — 999.95K must print "1.0M".
    if (n >= 999.5 && i < units.length - 1) {
        n /= 1000
        i++
    }
    return `${n >= 100 ? n.toFixed(0) : n.toFixed(1)}${units[i]}`
}

/** Seconds → h:mm:ss (or m:ss under an hour). */
export function fmtDuration(s: number): string {
    const t = Math.max(0, Math.round(s))
    const h = Math.floor(t / 3600)
    const m = Math.floor((t % 3600) / 60)
    const sec = t % 60
    return h > 0
        ? `${h}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`
        : `${m}:${String(sec).padStart(2, '0')}`
}

/** Unix seconds → short local date ("24 Nov 2026"). */
export function fmtDate(seconds: number): string {
    return new Date(seconds * 1000).toLocaleDateString(undefined, {
        day: 'numeric',
        month: 'short',
        year: 'numeric',
    })
}

/** Remaining-time estimate from bytes left and speed; null when unknown. */
export function fmtEta(completed: number, total: number, speed: number): string | null {
    if (total <= 0 || speed <= 0 || completed >= total) return null
    const s = Math.ceil((total - completed) / speed)
    if (s < 60) return `${s}s`
    if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`
    return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`
}

export function errMsg(e: unknown): string {
    return e instanceof Error ? e.message : String(e)
}
