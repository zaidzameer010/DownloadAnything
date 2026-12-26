import { expect, test } from 'bun:test'
import { resolveDownloadConflicts } from '../ui/src/download-conflicts'
import {
    fileNameFromUrl,
    formatSelection,
    pickMany,
    safeFilename,
    toggleIndex,
} from '../ui/src/files'
import { interceptKind, isFileUrl, isMediaFile } from '../ui/src/filter'
import { fmtBytesCompact } from '../ui/src/fmt'
import { isActiveStatus, isLiveStatus } from '../ui/src/status'
import { taskTotalBytes } from '../ui/src/tasks'

test('torrent selections are immutable across shared controls', () => {
    const original = new Set([1, 2])
    const selected = pickMany(original, [2, 3], true)
    expect([...original]).toEqual([1, 2])
    expect([...selected]).toEqual([1, 2, 3])
    expect([...pickMany(selected, [1, 3], false)]).toEqual([2])
    expect([...toggleIndex(original, 2)]).toEqual([1])
    expect([...toggleIndex(original, 3)]).toEqual([1, 2, 3])
    expect(formatSelection([5, 2, 3, 1, 2])).toBe('1-3,5')
})

test('live task controls reuse active-state classification and include seeding', () => {
    for (const status of ['active', 'waiting', 'postprocessing', 'selecting']) {
        expect(isActiveStatus(status)).toBe(true)
        expect(isLiveStatus(status)).toBe(true)
    }
    expect(isLiveStatus('seeding')).toBe(true)
    for (const status of ['paused', 'error', 'complete', 'removed']) {
        expect(isLiveStatus(status)).toBe(false)
    }
})

test('filename stems reject filesystem delimiters and all control characters', () => {
    expect(safeFilename('A/B:C*D?E"F<G>H|I\\J')).toBe('A B C D E F G H I J')
    expect(safeFilename(`before${String.fromCharCode(0, 31, 127, 159)}after... `)).toBe(
        'before after',
    )
    expect(safeFilename('safe-name (1)')).toBe('safe-name (1)')
})

test('non-media file urls route to file downloads, media and pages still probe', () => {
    for (const url of [
        'https://cdn.x/setup.exe',
        'https://cdn.x/app.dmg',
        'https://cdn.x/a.zip',
        'https://cdn.x/poster.jpg',
        'https://cdn.x/caps.srt',
        'https://cdn.x/font.woff2',
        'https://cdn.x/never-mapped.qwerty',
    ]) {
        expect(isFileUrl(url)).toBe(true)
    }
    for (const url of [
        'https://cdn.x/v.mp4',
        'https://cdn.x/a.m3u8',
        'https://cdn.x/track.mp3',
        'https://cdn.x/remote_control.php?file=a_720p.mp4',
        'https://cdn.x/article.html',
        'https://cdn.x/player.json',
        'https://cdn.x/watch',
        'https://cdn.x/watch?v=1',
        'not a url',
    ]) {
        expect(isFileUrl(url)).toBe(false)
    }
})

test('fileNameFromUrl decodes the last segment and refuses traversal names', () => {
    expect(fileNameFromUrl('https://cdn.x/dir/My%20App.dmg?token=1')).toBe('My App.dmg')
    expect(fileNameFromUrl('https://cdn.x/')).toBe('')
    expect(fileNameFromUrl('https://cdn.x/%2e%2e')).toBe('')
    expect(fileNameFromUrl('no url at all')).toBe('')
})

test('icon speed rates stay short enough for badge and overlay space', () => {
    expect(fmtBytesCompact(0)).toBe('0B')
    expect(fmtBytesCompact(45)).toBe('45.0B')
    expect(fmtBytesCompact(312_000)).toBe('312K')
    expect(fmtBytesCompact(2_130_000)).toBe('2.1M')
    expect(fmtBytesCompact(999_950)).toBe('1.0M')
    expect(fmtBytesCompact(1_400_000_000)).toBe('1.4G')
})

test('task rows read only positive known total sizes', () => {
    expect(taskTotalBytes({ totalLength: '1835008' })).toBe(1835008)
    expect(taskTotalBytes({ totalLength: '0' })).toBe(0)
    expect(taskTotalBytes({})).toBe(0)
})

test('replace conflict marks the request as overwrite', () => {
    const req = { kind: 'file', url: 'https://cdn.x/f.iso', filename: 'f.iso' }
    const check = { conflict: true, suggested: 'f (1).iso', dir: '/downloads' }
    expect(resolveDownloadConflicts([{ req, check }], 'override')).toEqual([
        { ...req, overwrite: true },
    ])
    expect(resolveDownloadConflicts([{ req, check }], 'rename')).toEqual([
        { ...req, filename: 'f (1).iso' },
    ])
    expect(resolveDownloadConflicts([{ req, check }], 'cancel')).toEqual([])
})

test('every manifest extension remains probeable and uses its stream pipeline', () => {
    for (const [ext, kind] of [
        ['m3u8', 'hls'],
        ['m3u', 'hls'],
        ['mpd', 'dash'],
    ]) {
        const url = `https://cdn.x/playlist.${ext}`
        expect(isFileUrl(url)).toBe(false)
        expect(isMediaFile({ url, ext })).toBe(true)
        expect(interceptKind({ url, ext })).toBe(kind)
    }
})
