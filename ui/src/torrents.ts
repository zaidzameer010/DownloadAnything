/** Torrent identifiers: magnet URIs, .torrent URLs and intercepted downloads. */

import type { ChromeDownloadMeta } from './types'

export function isMagnet(url: string): boolean {
    return url.trim().toLowerCase().startsWith('magnet:')
}

/** The magnet's dn parameter — the display name before metadata arrives. */
export function magnetName(url: string): string {
    const i = url.indexOf('?')
    if (i < 0) return ''
    try {
        return new URLSearchParams(url.slice(i + 1)).get('dn')?.trim() || ''
    } catch {
        return ''
    }
}

export function magnetInfoHash(url: string): string {
    const m = /urn:btih:([0-9a-zA-Z]{32,40})/i.exec(url)
    return m ? m[1].toLowerCase() : ''
}

/** An http(s) URL that names a .torrent file. */
export function isTorrentUrl(url: string): boolean {
    try {
        return /\.torrent$/i.test(new URL(url.trim()).pathname)
    } catch {
        return false
    }
}

/** A Chrome-intercepted download that is really a .torrent file. */
export function isTorrentDownload(dl: ChromeDownloadMeta): boolean {
    return (
        (dl.ext || '').toLowerCase() === 'torrent' ||
        (dl.mime || '').toLowerCase().includes('bittorrent')
    )
}
