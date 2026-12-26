/** Filename and file-list helpers: safe output names, torrent folder trees,
 *  and the range compressor shared with the backend's select-file syntax. */

/** Filesystem-safe filename stem from a page title. */
export function safeFilename(t: string): string {
    return t
        .replace(/[\\/:*?"<>|\p{Cc}]/gu, ' ')
        .replace(/\s+/g, ' ')
        .replace(/[. ]+$/, '')
        .trim()
        .slice(0, 150)
        .trim()
}

/** Best-effort filename from a URL's last path segment — decoded and
 *  delimiter-safe, or '' when the path names no file. */
export function fileNameFromUrl(url: string): string {
    try {
        const base = new URL(url.trim()).pathname.split('/').filter(Boolean).pop() ?? ''
        const name = safeFilename(decodeURIComponent(base))
        // A `%2e%2e` segment survives decoding and sanitizing as a bare `..` —
        // never a usable output name.
        return /^\.+$/.test(name) ? '' : name
    } catch {
        return ''
    }
}

/** Longest common directory of a set of absolute paths — the torrent root,
 *  used to show file rows relative to it ('' when nothing is shared). */
function commonDir(paths: string[]): string {
    const clean = paths.filter(Boolean)
    if (clean.length < 2) return ''
    const cut = (p: string) => {
        const i = Math.max(p.lastIndexOf('/'), p.lastIndexOf('\\'))
        return i > 0 ? p.slice(0, i) : ''
    }
    let root = cut(clean[0])
    for (const p of clean.slice(1)) {
        const dir = cut(p)
        while (root && !dir.startsWith(root)) {
            const i = Math.max(root.lastIndexOf('/'), root.lastIndexOf('\\'))
            if (i <= 0) return ''
            root = root.slice(0, i)
        }
        if (!root) return ''
    }
    return root
}

/** A node in the folder tree — '' name/path is the torrent root itself. */
export interface FileTreeNode<T> {
    name: string
    /** Relative dir path — stable key for expand/collapse state. */
    path: string
    dirs: FileTreeNode<T>[]
    files: { file: T; name: string }[]
}

/** Files nested into a directory tree under their common root — the folder
 *  view for torrent file lists. Order within each level is preserved. */
export function buildFileTree<T extends { path: string }>(files: T[]): FileTreeNode<T> {
    const root = commonDir(files.map((f) => f.path))
    const rel = (p: string) =>
        root && p.startsWith(root) ? p.slice(root.length).replace(/^[\\/]/, '') : p
    const tree: FileTreeNode<T> = { name: '', path: '', dirs: [], files: [] }
    const byPath = new Map<string, FileTreeNode<T>>([['', tree]])
    for (const file of files) {
        const segs = rel(file.path).split(/[\\/]/)
        let node = tree
        let prefix = ''
        for (const seg of segs.slice(0, -1)) {
            prefix = prefix ? `${prefix}/${seg}` : seg
            let child = byPath.get(prefix)
            if (!child) {
                child = { name: seg, path: prefix, dirs: [], files: [] }
                byPath.set(prefix, child)
                node.dirs.push(child)
            }
            node = child
        }
        node.files.push({ file, name: segs[segs.length - 1] })
    }
    return tree
}

/** 1-based indices → aria2's select-file syntax ("1-3,5"). */
export function formatSelection(indices: number[]): string {
    const nums = [...new Set(indices.filter((i) => i > 0))].sort((a, b) => a - b)
    const parts: string[] = []
    let start = 0
    let prev = 0
    for (const n of nums) {
        if (start === 0) {
            start = prev = n
        } else if (n === prev + 1) {
            prev = n
        } else {
            parts.push(start === prev ? String(start) : `${start}-${prev}`)
            start = prev = n
        }
    }
    if (start) parts.push(start === prev ? String(start) : `${start}-${prev}`)
    return parts.join(',')
}

export function pickMany(set: Set<number>, indices: number[], select: boolean): Set<number> {
    const next = new Set(set)
    for (const i of indices) {
        if (select) next.add(i)
        else next.delete(i)
    }
    return next
}

export function toggleIndex(set: Set<number>, index: number): Set<number> {
    const next = new Set(set)
    if (next.has(index)) next.delete(index)
    else next.add(index)
    return next
}
