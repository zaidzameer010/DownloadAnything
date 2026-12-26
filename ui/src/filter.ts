// The UI's media/file classification for the path it owns itself: Chrome-
// intercepted downloads. Which bucket a req routes to (hls/dash/file),
// whether postprocessing applies, and the words + icon the intercept sheet
// shows. Extraction results arrive already filtered by the backend: yt-dlp
// pages keep their full valid list in extractor order, custom/extension
// results are ranked. The UI never re-filters or re-ranks them.
//
// The extension vocabulary comes from `taxonomy.ts`, kept in sync with the
// Python ranker by the contract suite. The file-kind sets below are UI presentation
// only — no other layer labels a `.dmg` "Disk image".

import {
    Box,
    File,
    FileCode,
    FileText,
    FileZipper,
    Filmstrip,
    HardDrive,
    MusicNote,
    Picture,
} from '@gravity-ui/icons'
import {
    AUDIO_EXTS,
    DASH_EXTS,
    HLS_EXTS,
    IMAGE_EXTS,
    MANIFEST_EXTS,
    RETIRED_EXTS,
    SCRIPT_EXTS,
    VIDEO_EXTS,
} from './taxonomy'
import type { ChromeDownloadMeta } from './types'

/** A playlist still reads as video in a file list. */
const VIDEO_LABEL_EXT = new Set([...VIDEO_EXTS, ...MANIFEST_EXTS])

const ARCHIVE_EXT = new Set([
    'zip',
    'rar',
    '7z',
    'tar',
    'gz',
    'bz2',
    'xz',
    'zst',
    'tgz',
    'lz',
    'lz4',
    'cab',
])
const DISK_EXT = new Set(['dmg', 'iso', 'img', 'vhd', 'vhdx', 'vmdk'])
const INSTALLER_EXT = new Set(['exe', 'msi', 'msix', 'pkg', 'deb', 'rpm', 'appimage', 'apk', 'ipa'])
const DOC_EXT = new Set(['pdf', 'doc', 'docx', 'odt', 'rtf', 'txt', 'md', 'epub', 'pages'])
const SHEET_EXT = new Set(['xls', 'xlsx', 'ods', 'csv', 'tsv', 'numbers'])
const DECK_EXT = new Set(['ppt', 'pptx', 'odp', 'key'])
const FONT_EXT = new Set(['ttf', 'otf', 'woff', 'woff2'])
const CODE_EXT = new Set([
    'js',
    'ts',
    'jsx',
    'tsx',
    'py',
    'rb',
    'go',
    'rs',
    'c',
    'h',
    'cpp',
    'hpp',
    'cs',
    'java',
    'kt',
    'swift',
    'php',
    'sh',
    'json',
    'xml',
    'yml',
    'yaml',
    'toml',
    'ini',
    'sql',
    'lua',
    'vue',
    'svelte',
])
const ARCHIVE_MIME = new Set([
    'application/zip',
    'application/x-rar-compressed',
    'application/vnd.rar',
    'application/x-7z-compressed',
    'application/gzip',
    'application/x-tar',
    'application/x-bzip2',
    'application/x-xz',
    'application/zstd',
])
const CODE_MIME = /json|javascript|ecmascript|xml|typescript/

/** Path extensions that can still produce media when fetched — media files
 *  and manifests, media-serving script paths (`remote_control.php?file=…`),
 *  HTML pages and player configs the extractor scrapes. Any other path
 *  extension names a plain file: probing it would download the bytes just
 *  to scrape them, so it routes to a direct file download instead. */
const PROBE_EXTS = new Set([
    ...VIDEO_EXTS,
    ...AUDIO_EXTS,
    ...MANIFEST_EXTS,
    ...SCRIPT_EXTS,
    'html',
    'htm',
    'json',
    'xml',
])

/** A pasted URL naming a plain non-media file — routed to a file download,
 *  never probed. Extensionless URLs and pages always probe. */
export function isFileUrl(raw: string): boolean {
    let base: string
    try {
        base = new URL(raw.trim()).pathname.split('/').filter(Boolean).pop() ?? ''
    } catch {
        return false
    }
    const dot = base.lastIndexOf('.')
    return dot > 0 && !PROBE_EXTS.has(base.slice(dot + 1).toLowerCase())
}

/** Intercepted download → the req media bucket — manifest types route the
 *  engine's stream pipeline, everything else is a plain file fetch. */
export function interceptKind(dl: ChromeDownloadMeta): 'hls' | 'dash' | 'file' {
    return describeFile(dl).stream ?? 'file'
}

/** True when ffmpeg postprocessing is even meaningful — a remux/embed pass
 *  over a binary can only corrupt it. */
export function isMediaFile(dl: ChromeDownloadMeta): boolean {
    return describeFile(dl).media
}

type FileKind = {
    label: string
    Icon: React.ComponentType<React.SVGProps<SVGSVGElement>>
    /** Bytes are media — the postprocess gate. Retired containers are not. */
    media: boolean
    /** Stream bucket for the intercept req, when the file is a manifest. */
    stream?: 'hls' | 'dash'
}

/** What the file label needs — a Chrome download, a torrent entry or a URL
 *  all know these two. */
export type FileHint = { mime?: string; ext?: string }

/** Mime + extension → the words and icon a person would use for this file,
 *  not the words a server would. Mime wins for broad media classes; the ext
 *  carries the load for formats servers label octet-stream. */
export function describeFile(dl: FileHint): FileKind {
    const mime = (dl.mime || '').split(';')[0].trim().toLowerCase()
    const ext = (dl.ext || '').toLowerCase()
    const retired = RETIRED_EXTS.has(ext)
    if (
        mime.startsWith('video/') ||
        mime.includes('mpegurl') ||
        mime.includes('dash') ||
        VIDEO_LABEL_EXT.has(ext)
    ) {
        const stream =
            mime.includes('mpegurl') || HLS_EXTS.has(ext)
                ? 'hls'
                : mime.includes('dash') || DASH_EXTS.has(ext)
                  ? 'dash'
                  : undefined
        return { label: 'Video', Icon: Filmstrip, media: !retired, stream }
    }
    if (mime.startsWith('audio/') || AUDIO_EXTS.has(ext))
        return { label: 'Audio', Icon: MusicNote, media: !retired }
    if (mime.startsWith('image/') || IMAGE_EXTS.has(ext))
        return { label: 'Image', Icon: Picture, media: false }
    if (ARCHIVE_MIME.has(mime) || ARCHIVE_EXT.has(ext))
        return { label: 'Archive', Icon: FileZipper, media: false }
    if (DISK_EXT.has(ext) || mime.includes('diskimage') || mime.includes('iso9660'))
        return { label: 'Disk image', Icon: HardDrive, media: false }
    if (INSTALLER_EXT.has(ext) || mime.includes('msdownload') || mime.includes('installer'))
        return { label: 'Installer', Icon: Box, media: false }
    if (FONT_EXT.has(ext) || mime.startsWith('font/'))
        return { label: 'Font', Icon: FileText, media: false }
    if (CODE_EXT.has(ext) || CODE_MIME.test(mime))
        return { label: 'Code', Icon: FileCode, media: false }
    if (DOC_EXT.has(ext) || mime.startsWith('text/'))
        return { label: 'Document', Icon: FileText, media: false }
    if (SHEET_EXT.has(ext)) return { label: 'Spreadsheet', Icon: FileText, media: false }
    if (DECK_EXT.has(ext)) return { label: 'Presentation', Icon: FileText, media: false }
    return { label: 'File', Icon: File, media: false }
}
