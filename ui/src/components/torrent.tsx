import {
    ArrowDown,
    ArrowDownToLine,
    ArrowUp,
    ChevronRight,
    Folder,
    FolderOpen,
    Magnet,
} from '@gravity-ui/icons'
import { Button, Checkbox, Modal, Spinner, toast } from '@heroui/react'
import { type ReactNode, useMemo, useState } from 'react'
import { useDownloadSubmission } from '../download-submission'
import { buildFileTree, type FileTreeNode, formatSelection } from '../files'
import { describeFile } from '../filter'
import { errMsg, fmtBytes } from '../fmt'
import { setTorrentFiles } from '../tauri'
import { isMagnet, magnetInfoHash, magnetName } from '../torrents'
import type { Category, DownloadInfo, DownloadReq } from '../types'
import { useSelection } from '../use-selection'
import { useTorrentPreview } from '../use-torrent-preview'
import { CategorySelect } from './categories'
import type { Job } from './probe'
import { SelectAllButtons } from './select-all'
import { StatusAlert } from './status-alert'
import { Tag } from './tag'

type TorrentFileEntry = { index?: string; path: string; length?: string }

/** The probe job a torrent card renders — the fields it reads. */
type TorrentJob = Pick<Job, 'id' | 'input' | 'contexts' | 'referer' | 'torrent'>

function SortHeader({
    label,
    active,
    direction,
    onPress,
}: {
    label: string
    active: boolean
    direction: 1 | -1
    onPress: () => void
}) {
    return (
        <button
            type="button"
            onClick={onPress}
            className={`eyebrow inline-flex h-7 items-center gap-1 rounded-full px-2 transition-colors hover:text-foreground ${
                active ? 'text-foreground-secondary' : ''
            }`}
        >
            {label}
            {active &&
                (direction === 1 ? (
                    <ArrowUp width={10} height={10} />
                ) : (
                    <ArrowDown width={10} height={10} />
                ))}
        </button>
    )
}

export function TorrentFileList({
    files,
    picked,
    onToggle,
    onToggleDir,
    onAll,
    maxH = 'max-h-52',
}: {
    files: TorrentFileEntry[]
    picked: Set<number>
    onToggle: (index: number) => void
    onToggleDir?: (indices: number[], select: boolean) => void
    onAll?: (select: boolean) => void
    maxH?: string
}) {
    const tree = useMemo(() => buildFileTree(files), [files])
    const [collapsed, setCollapsed] = useState<Set<string>>(new Set())
    const [sort, setSort] = useState<{ key: 'name' | 'size'; dir: 1 | -1 }>({
        key: 'name',
        dir: 1,
    })
    const toggleCollapse = (path: string) =>
        setCollapsed((c) => {
            const next = new Set(c)
            if (next.has(path)) next.delete(path)
            else next.add(path)
            return next
        })
    const sortBy = (key: 'name' | 'size') =>
        setSort((s) => (s.key === key ? { key, dir: (s.dir * -1) as 1 | -1 } : { key, dir: 1 }))

    // One walk per tree, not one walk per sort comparison — the directory
    // list sorts by subtree size and every comparator used to re-collect it.
    const stats = useMemo(() => {
        const map = new Map<FileTreeNode<TorrentFileEntry>, { idxs: number[]; size: number }>()
        const walk = (n: FileTreeNode<TorrentFileEntry>) => {
            const out = { idxs: [] as number[], size: 0 }
            for (const { file } of n.files) {
                out.idxs.push(Number(file.index ?? 0))
                out.size += Number(file.length ?? 0)
            }
            for (const d of n.dirs) {
                const sub = walk(d)
                out.idxs.push(...sub.idxs)
                out.size += sub.size
            }
            map.set(n, out)
            return out
        }
        walk(tree)
        return map
    }, [tree])
    const collect = (n: FileTreeNode<TorrentFileEntry>) => stats.get(n) ?? { idxs: [], size: 0 }

    const sortedDirs = (dirs: FileTreeNode<TorrentFileEntry>[]) =>
        [...dirs].sort((a, b) =>
            sort.key === 'size'
                ? (collect(a).size - collect(b).size) * sort.dir
                : a.name.localeCompare(b.name) * sort.dir,
        )
    const sortedFiles = (list: { file: TorrentFileEntry; name: string }[]) =>
        [...list].sort((a, b) =>
            sort.key === 'size'
                ? (Number(a.file.length ?? 0) - Number(b.file.length ?? 0)) * sort.dir
                : a.name.localeCompare(b.name) * sort.dir,
        )

    const fileRow = (f: TorrentFileEntry, name: string) => {
        const idx = Number(f.index ?? 0)
        const { Icon } = describeFile({
            ext: name.includes('.') ? name.split('.').pop() : '',
        })
        return (
            <li key={`${f.index}:${f.path}`} className="min-w-0">
                <Checkbox
                    isSelected={picked.has(idx)}
                    onChange={() => onToggle(idx)}
                    className="w-full rounded-md px-2 py-1.5 transition-colors hover:bg-(--state-hover-bg)"
                >
                    <Checkbox.Content className="flex w-full min-w-0 items-center gap-2">
                        <Checkbox.Control className="shrink-0">
                            <Checkbox.Indicator />
                        </Checkbox.Control>
                        <Icon width={13} height={13} className="shrink-0 text-muted" />
                        <span
                            className="min-w-0 flex-1 truncate font-mono text-meta text-foreground-secondary"
                            title={f.path}
                        >
                            {name}
                        </span>
                        {f.length && (
                            <span className="shrink-0 font-mono text-caption tabular-nums text-muted">
                                {fmtBytes(Number(f.length))}
                            </span>
                        )}
                    </Checkbox.Content>
                </Checkbox>
            </li>
        )
    }

    const dirNode = (node: FileTreeNode<TorrentFileEntry>): ReactNode => {
        const { idxs, size } = collect(node)
        const sel = idxs.filter((i) => picked.has(i)).length
        const open = !collapsed.has(node.path)
        return (
            <div key={node.path} className="flex min-w-0 flex-col">
                <div className="flex items-center rounded-md px-1.5 transition-colors hover:bg-(--state-hover-bg)">
                    {onToggleDir && (
                        <Checkbox
                            isSelected={idxs.length > 0 && sel === idxs.length}
                            onChange={() => onToggleDir(idxs, sel !== idxs.length)}
                            className="shrink-0 ps-1"
                        >
                            <Checkbox.Content className="flex items-center">
                                <Checkbox.Control className="shrink-0">
                                    <Checkbox.Indicator />
                                </Checkbox.Control>
                            </Checkbox.Content>
                        </Checkbox>
                    )}
                    <button
                        type="button"
                        onClick={() => toggleCollapse(node.path)}
                        aria-expanded={open}
                        aria-label={`${open ? 'Collapse' : 'Expand'} ${node.name}`}
                        className="flex min-w-0 flex-1 items-center gap-1.5 rounded-md px-1.5 py-1.5 text-left"
                    >
                        <ChevronRight
                            width={11}
                            height={11}
                            className={`shrink-0 text-muted transition-transform duration-150 ${open ? 'rotate-90' : ''}`}
                        />
                        {open ? (
                            <FolderOpen width={13} height={13} className="shrink-0 text-muted" />
                        ) : (
                            <Folder width={13} height={13} className="shrink-0 text-muted" />
                        )}
                        <span className="min-w-0 flex-1 truncate text-meta font-medium text-foreground-secondary">
                            {node.name}
                        </span>
                        {size > 0 && (
                            <span className="shrink-0 font-mono text-caption tabular-nums text-muted">
                                {fmtBytes(size)}
                            </span>
                        )}
                    </button>
                </div>
                {open && (
                    <div className="ms-3.5 flex min-w-0 flex-col border-s border-separator ps-1.5">
                        <ul className="flex flex-col">
                            {sortedFiles(node.files).map(({ file, name }) => fileRow(file, name))}
                        </ul>
                        {sortedDirs(node.dirs).map(dirNode)}
                    </div>
                )}
            </div>
        )
    }

    const rootFiles = (
        <ul className="flex flex-col">
            {sortedFiles(tree.files).map(({ file, name }) => fileRow(file, name))}
        </ul>
    )

    return (
        <div className="density-compact surface-panel flex w-full flex-col gap-2 p-2.5 text-left">
            {onAll && (
                <div className="flex items-center justify-between px-1">
                    <span className="eyebrow">
                        {files.length} file{files.length === 1 ? '' : 's'}
                    </span>
                    <SelectAllButtons onAll={onAll} />
                </div>
            )}
            <div className="flex items-center justify-between border-b border-separator px-0.5 pb-1">
                <SortHeader
                    label="Filename"
                    active={sort.key === 'name'}
                    direction={sort.dir}
                    onPress={() => sortBy('name')}
                />
                <SortHeader
                    label="Size"
                    active={sort.key === 'size'}
                    direction={sort.dir}
                    onPress={() => sortBy('size')}
                />
            </div>
            <div className={`flex ${maxH} flex-col overflow-y-auto`}>
                {sortedDirs(tree.dirs).map(dirNode)}
                {rootFiles}
            </div>
        </div>
    )
}

/** Magnet / .torrent probe card. Magnets go straight to the download (the
 *  picker opens when metadata lands); a .torrent URL is inspected first so
 *  the file list is picked before anything is added. */
export function TorrentJobCard({
    job,
    cats,
    onAdded,
}: {
    job: TorrentJob
    cats: Category[]
    /** Fired after the task was accepted — the probe modal closes itself when
     *  no media rows remain, so the picker isn't stacked on top of it. */
    onAdded?: () => void
}) {
    const [cat, setCat] = useState('')
    const magnet = isMagnet(job.input)
    const data = job.torrent
    const { preview, error, picked, toggle, toggleDir, setAll } = useTorrentPreview(
        magnet
            ? null
            : data
              ? { data }
              : {
                    url: job.input,
                    referer: job.referer,
                    contexts: job.contexts,
                },
    )
    const { busy, download, conflictDialog } = useDownloadSubmission({
        successMessage: 'Torrent added',
        successDescription: magnet
            ? 'Pick files when the metadata arrives'
            : `${picked.size} file${picked.size === 1 ? '' : 's'} selected`,
        onAdded,
    })
    const hash = magnetInfoHash(job.input)
    const name = magnet ? magnetName(job.input) || hash : preview?.name || ''

    const request = (): DownloadReq =>
        magnet
            ? {
                  url: job.input,
                  kind: 'torrent',
                  filenameHint: magnetName(job.input) || undefined,
                  referer: job.referer,
                  category: cat || undefined,
                  createdAt: Math.floor(Date.now() / 1000),
              }
            : {
                  url: data ? '' : job.input,
                  kind: 'torrent',
                  torrent: preview?.torrent,
                  filenameHint: preview?.name,
                  selectFiles: formatSelection([...picked]),
                  referer: job.referer,
                  category: cat || undefined,
                  createdAt: Math.floor(Date.now() / 1000),
              }

    const canSubmit = magnet || (!!preview && picked.size > 0)

    return (
        <section className="rise-in flex flex-col gap-3">
            <div className="surface-panel flex flex-col gap-2 p-3.5">
                <div className="flex items-center gap-2.5">
                    <Magnet width={14} height={14} className="shrink-0 text-muted" />
                    <span
                        className="min-w-0 flex-1 truncate text-body font-medium text-foreground"
                        title={job.input}
                    >
                        {name || (magnet ? 'Magnet link' : 'Torrent file')}
                    </span>
                    <Tag className="shrink-0">
                        {magnet ? 'magnet' : data ? '.torrent' : 'torrent'}
                    </Tag>
                </div>
                {magnet && (
                    <p className="truncate font-mono text-caption text-muted" title={job.input}>
                        {hash || job.input}
                    </p>
                )}
            </div>
            {magnet ? null : error ? (
                <StatusAlert status="danger">
                    <span title={error}>{error}</span>
                </StatusAlert>
            ) : !preview ? (
                <div className="flex items-center gap-2 text-meta text-muted">
                    <Spinner size="sm" />
                    Reading torrent…
                </div>
            ) : (
                <>
                    <p className="font-mono text-meta tabular-nums text-muted">
                        {fmtBytes(Number(preview.totalLength ?? 0))}
                        {preview.mode === 'multi' ? ' · multi-file' : ' · single file'}
                    </p>
                    <TorrentFileList
                        files={preview.files ?? []}
                        picked={picked}
                        onToggle={toggle}
                        onToggleDir={toggleDir}
                        onAll={setAll}
                    />
                </>
            )}
            <div className="flex items-center justify-between gap-2 border-t border-separator pt-3">
                <CategorySelect cats={cats} value={cat} onChange={setCat} />
                <Button
                    size="sm"
                    variant="primary"
                    className="gap-1.5"
                    isDisabled={busy || !canSubmit}
                    onPress={() => void download(request())}
                >
                    <ArrowDownToLine width={14} height={14} />
                    {busy
                        ? 'Adding…'
                        : magnet
                          ? 'Download'
                          : `Download ${picked.size} file${picked.size === 1 ? '' : 's'}`}
                </Button>
            </div>
            {conflictDialog}
        </section>
    )
}

/** File picker for a magnet parked by pause-metadata — auto-opened when the
 *  metadata arrives and reachable from the row's "select files" action. */
export function TorrentPickerDialog({
    item,
    onClose,
}: {
    item?: DownloadInfo
    onClose: () => void
}) {
    const files = item?.files ?? []
    const { picked, toggle, toggleDir, setAll } = useSelection(files.map((f) => Number(f.index)))
    const [busy, setBusy] = useState(false)

    const selectedBytes = files
        .filter((f) => picked.has(Number(f.index)))
        .reduce((n, f) => n + Number(f.length ?? 0), 0)

    const submit = async () => {
        if (!item || busy || picked.size === 0) return
        setBusy(true)
        try {
            await setTorrentFiles(item.gid, [...picked])
            toast.success('Download started', {
                description: `${picked.size} of ${files.length} files`,
            })
            onClose()
        } catch (e) {
            toast.danger('File selection failed', { description: errMsg(e) })
        } finally {
            setBusy(false)
        }
    }

    return (
        <Modal.Backdrop isOpen={!!item} onOpenChange={(o) => !o && onClose()}>
            <Modal.Container>
                <Modal.Dialog className="sm:max-w-136">
                    <Modal.CloseTrigger />
                    <Modal.Header>
                        <Modal.Heading>
                            <span className="flex items-center gap-2">
                                <Magnet width={14} height={14} className="text-muted" />
                                Choose files
                            </span>
                        </Modal.Heading>
                        <p className="max-w-[50ch] text-pretty text-meta leading-relaxed text-muted">
                            Only the checked files download. You can add the rest later by resuming
                            this task.
                        </p>
                    </Modal.Header>
                    <Modal.Body className="flex flex-col gap-3">
                        <p
                            className="truncate text-body font-medium text-foreground"
                            title={item?.bittorrent?.name}
                        >
                            {item?.bittorrent?.name || 'Torrent'}
                        </p>
                        <TorrentFileList
                            files={files}
                            picked={picked}
                            onToggle={toggle}
                            onToggleDir={toggleDir}
                            onAll={setAll}
                            maxH="max-h-[45vh]"
                        />
                        <div className="flex items-center justify-between font-mono text-meta tabular-nums text-muted">
                            <span>
                                {picked.size} of {files.length} selected
                            </span>
                            <span>{fmtBytes(selectedBytes)}</span>
                        </div>
                    </Modal.Body>
                    <Modal.Footer className="justify-end gap-2 border-t border-separator pt-4">
                        <Button slot="close" variant="secondary" size="sm" onPress={onClose}>
                            Cancel
                        </Button>
                        <Button
                            variant="primary"
                            size="sm"
                            isDisabled={busy || picked.size === 0}
                            onPress={() => void submit()}
                        >
                            {busy
                                ? 'Starting…'
                                : `Download ${picked.size} file${picked.size === 1 ? '' : 's'}`}
                        </Button>
                    </Modal.Footer>
                </Modal.Dialog>
            </Modal.Container>
        </Modal.Backdrop>
    )
}
