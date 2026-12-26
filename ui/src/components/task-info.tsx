import { ArrowRotateLeft, Folder, FolderOpen, Pause, Play } from '@gravity-ui/icons'
import { Button, Drawer, ProgressBar, Tabs } from '@heroui/react'
import type { ReactNode } from 'react'
import { buildFileTree, type FileTreeNode } from '../files'
import { fmtBytes, fmtDate, fmtDuration } from '../fmt'
import { type TaskAction, type TaskUiAction, taskActionLabel } from '../status'
import { taskEta, taskFlags, taskName, taskProgress, taskState } from '../tasks'
import { thumbUrl } from '../tauri'
import type { DownloadInfo } from '../types'
import { StatusAlert } from './status-alert'
import { TaskStatusMark } from './task-status'

/** One label/value row inside the details drawer table. */
function InfoRow({
    label,
    value,
    mono = true,
}: {
    label: string
    value?: ReactNode
    mono?: boolean
}) {
    if (value == null || value === '') return null
    return (
        <tr className="border-b border-separator/50 last:border-b-0">
            <th
                scope="row"
                className="w-28 py-(--density-cell-py) pe-4 text-left align-baseline text-caption font-normal text-muted"
            >
                {label}
            </th>
            <td
                className={`min-w-0 wrap-break-word py-(--density-cell-py) align-baseline text-caption text-foreground-secondary ${
                    mono ? 'font-mono tabular-nums' : ''
                }`}
            >
                {value}
            </td>
        </tr>
    )
}

/** Grouped key/value table — the drawer's layout primitive. */
function InfoSection({ title, children }: { title: string; children: ReactNode }) {
    return (
        <section className="flex flex-col gap-2">
            <h3 className="eyebrow px-1">{title}</h3>
            <div className="surface-panel px-3.5 py-1.5">
                <table className="w-full table-fixed border-collapse">
                    <tbody>{children}</tbody>
                </table>
            </div>
        </section>
    )
}

/** Right-side inspector — every field the task snapshot carries, live. */
export function TaskInfoDrawer({
    item,
    act,
    pendingAction,
    controlsDisabled = false,
    onClose,
}: {
    item?: DownloadInfo
    act: (gid: string, action: TaskUiAction) => void
    pendingAction?: TaskAction
    controlsDisabled?: boolean
    onClose: () => void
}) {
    const done = Number(item?.completedLength ?? 0)
    const total = Number(item?.totalLength ?? 0)
    const speed = Number(item?.downloadSpeed ?? 0)
    const eta = item ? taskEta(item) : null
    const bt = item?.bittorrent
    const stream = item?.stream
    const url = item?.downloadanything?.url || ''
    const path = item?.files?.[0]?.path
    const fraction = item ? taskProgress(item) : null
    const progress = fraction != null ? Math.min(100, fraction * 100) : null
    const q = item?.downloadanything?.quality
    const quality = q
        ? [
              q.audioOnly ? 'audio only' : q.height ? `${q.height}p` : '',
              q.bandwidth ? `${(q.bandwidth / 1e6).toFixed(1)} Mbps` : '',
          ]
              .filter(Boolean)
              .join(' · ') || undefined
        : undefined
    const up = Number(bt?.uploadSpeed ?? 0)
    const flags = item ? taskFlags(item) : null
    const isComplete = flags?.done ?? false
    const isPaused = flags?.paused ?? false
    const isError = flags?.error ?? false
    const isActive = flags?.active ?? false
    const isProcessing = flags?.processing ?? false
    const disabled = controlsDisabled || !!pendingAction
    const state = item ? taskState(item) : null

    return (
        <Drawer.Backdrop isOpen={!!item} onOpenChange={(o) => !o && onClose()}>
            <Drawer.Content placement="right">
                <Drawer.Dialog className="h-full w-full sm:max-w-130">
                    <Drawer.CloseTrigger />
                    <Drawer.Header className="flex flex-col gap-3">
                        <Drawer.Heading
                            className="truncate text-title font-semibold text-foreground"
                            title={item ? taskName(item) : ''}
                        >
                            {item ? taskName(item) : 'Task'}
                        </Drawer.Heading>
                        {item && (
                            <div className="flex flex-col gap-2.5">
                                <div className="flex flex-wrap items-center gap-3">
                                    <TaskStatusMark d={item} pendingAction={pendingAction} />
                                    {total > 0 ? (
                                        <span className="font-mono text-meta tabular-nums text-muted">
                                            {fmtBytes(total)}
                                        </span>
                                    ) : done > 0 ? (
                                        <span className="font-mono text-meta tabular-nums text-muted">
                                            {fmtBytes(done)}
                                        </span>
                                    ) : null}
                                </div>
                                {!isComplete && (total > 0 || done > 0 || isActive) && (
                                    <div className="flex flex-col gap-1.5">
                                        <ProgressBar
                                            aria-label="Task progress"
                                            value={progress ?? 0}
                                            isIndeterminate={progress == null && isActive}
                                            className={state?.barClass}
                                        >
                                            <ProgressBar.Track className="h-1">
                                                <ProgressBar.Fill />
                                            </ProgressBar.Track>
                                        </ProgressBar>
                                        <div className="flex items-center justify-between font-mono text-caption tabular-nums text-muted">
                                            <span>
                                                {progress != null
                                                    ? `${progress.toFixed(1)}%`
                                                    : 'Starting'}
                                            </span>
                                            <span>
                                                {total > 0
                                                    ? `${fmtBytes(done)} / ${fmtBytes(total)}`
                                                    : fmtBytes(done)}
                                                {speed > 0 ? ` · ${fmtBytes(speed)}/s` : ''}
                                            </span>
                                        </div>
                                    </div>
                                )}
                            </div>
                        )}
                    </Drawer.Header>
                    <Drawer.Body className="density-compact flex flex-col gap-4">
                        {item?.downloadanything?.thumbnail && (
                            <img
                                src={thumbUrl(
                                    item.downloadanything.thumbnail,
                                    item.downloadanything.referer,
                                )}
                                alt=""
                                referrerPolicy="no-referrer"
                                className="thumb-outline h-auto max-h-64 w-full shrink-0 rounded-md bg-surface-secondary object-contain"
                                onError={(e) => {
                                    e.currentTarget.style.display = 'none'
                                }}
                            />
                        )}

                        <Tabs defaultSelectedKey="details" className="flex flex-col gap-4">
                            <Tabs.List
                                aria-label="Task info sections"
                                className="capsule w-fit min-w-0"
                            >
                                <Tabs.Tab
                                    id="details"
                                    className="h-7 w-auto gap-2 px-2.5 text-meta font-medium"
                                >
                                    Details
                                    <Tabs.Indicator />
                                </Tabs.Tab>
                                {bt && (
                                    <Tabs.Tab
                                        id="torrent"
                                        className="h-7 w-auto gap-2 px-2.5 text-meta font-medium"
                                    >
                                        Torrent
                                        <Tabs.Indicator />
                                    </Tabs.Tab>
                                )}
                                {item?.files && item.files.length > 0 && (
                                    <Tabs.Tab
                                        id="files"
                                        className="h-7 w-auto gap-2 px-2.5 text-meta font-medium"
                                    >
                                        {item.files.length > 1
                                            ? `Files ${item.files.length}`
                                            : 'File'}
                                        <Tabs.Indicator />
                                    </Tabs.Tab>
                                )}
                            </Tabs.List>

                            <Tabs.Panel
                                id="details"
                                className="mt-0 flex flex-col gap-4 p-0 outline-none"
                            >
                                <InfoSection title="Overview">
                                    <InfoRow
                                        label="Title"
                                        value={item?.downloadanything?.title}
                                        mono={false}
                                    />
                                    <InfoRow
                                        label="Duration"
                                        value={
                                            item?.downloadanything?.durationSecs
                                                ? fmtDuration(item.downloadanything.durationSecs)
                                                : undefined
                                        }
                                    />
                                    <InfoRow
                                        label="Uploader"
                                        value={item?.downloadanything?.uploader}
                                        mono={false}
                                    />
                                    <InfoRow
                                        label="Published"
                                        value={
                                            item?.downloadanything?.publishedAt
                                                ? fmtDate(item.downloadanything.publishedAt)
                                                : undefined
                                        }
                                    />
                                    <InfoRow
                                        label="Dimensions"
                                        value={
                                            item?.downloadanything?.width &&
                                            item.downloadanything.height
                                                ? `${item.downloadanything.width}×${item.downloadanything.height}`
                                                : undefined
                                        }
                                    />
                                    <InfoRow
                                        label="Description"
                                        value={item?.downloadanything?.description}
                                        mono={false}
                                    />
                                    <InfoRow
                                        label="Created"
                                        value={
                                            item?.createdAt
                                                ? new Date(item.createdAt * 1000).toLocaleString()
                                                : undefined
                                        }
                                    />
                                    <InfoRow label="Task ID" value={item?.gid} />
                                    <InfoRow label="Path" value={path} />
                                </InfoSection>

                                <InfoSection title="Transfer">
                                    {!isComplete && (
                                        <InfoRow
                                            label="Progress"
                                            value={
                                                progress != null
                                                    ? `${progress.toFixed(1)}%`
                                                    : undefined
                                            }
                                        />
                                    )}
                                    <InfoRow
                                        label="Downloaded"
                                        value={
                                            !isComplete && done > 0
                                                ? `${fmtBytes(done)}${total > 0 ? ` / ${fmtBytes(total)}` : ''}`
                                                : undefined
                                        }
                                    />
                                    <InfoRow
                                        label="Size"
                                        value={
                                            total > 0 && (isComplete || done === 0)
                                                ? fmtBytes(total)
                                                : undefined
                                        }
                                    />
                                    {item?.playlist && (
                                        <InfoRow
                                            label="Items done"
                                            value={`${(item.playlist.items ?? []).filter((i) => i.status === 'complete').length} / ${(item.playlist.items ?? []).length}`}
                                        />
                                    )}
                                    <InfoRow
                                        label="Speed"
                                        value={speed > 0 ? `${fmtBytes(speed)}/s` : undefined}
                                    />
                                    <InfoRow label="ETA" value={eta ?? undefined} />
                                    {item?.fragments && (
                                        <InfoRow
                                            label="Segments"
                                            value={`${item.fragments.done} / ${item.fragments.total}`}
                                        />
                                    )}
                                </InfoSection>

                                {stream && (
                                    <InfoSection title="Stream">
                                        <InfoRow label="Phase" value={stream.phase} />
                                        <InfoRow
                                            label="Protocol"
                                            value={stream.protocol?.toUpperCase()}
                                        />
                                        {(stream.tracks ?? []).map((t) => (
                                            <InfoRow
                                                key={t.id}
                                                label={t.label || t.kind}
                                                value={
                                                    <>
                                                        {t.status}
                                                        {(t.downloaded ?? 0) > 0
                                                            ? ` · ${fmtBytes(t.downloaded ?? 0)}`
                                                            : ''}
                                                        {t.total ? ` / ${fmtBytes(t.total)}` : ''}
                                                    </>
                                                }
                                            />
                                        ))}
                                    </InfoSection>
                                )}

                                {(url ||
                                    item?.downloadanything?.pageUrl ||
                                    item?.downloadanything?.referer ||
                                    item?.downloadanything?.media ||
                                    item?.downloadanything?.reprId ||
                                    quality ||
                                    item?.downloadanything?.filenameHint) && (
                                    <InfoSection title="Source">
                                        <InfoRow label="URL" value={url || undefined} />
                                        <InfoRow
                                            label="Page"
                                            value={item?.downloadanything?.pageUrl}
                                        />
                                        <InfoRow
                                            label="Referer"
                                            value={item?.downloadanything?.referer}
                                        />
                                        <InfoRow
                                            label="Media"
                                            value={item?.downloadanything?.media}
                                        />
                                        <InfoRow
                                            label="Format"
                                            value={item?.downloadanything?.reprId}
                                        />
                                        <InfoRow label="Quality" value={quality} mono={false} />
                                        <InfoRow
                                            label="Name hint"
                                            value={item?.downloadanything?.filenameHint}
                                        />
                                    </InfoSection>
                                )}
                            </Tabs.Panel>

                            {bt && (
                                <Tabs.Panel
                                    id="torrent"
                                    className="mt-0 flex flex-col gap-4 p-0 outline-none"
                                >
                                    <InfoSection title="Torrent">
                                        <InfoRow label="Name" value={bt.name} />
                                        <InfoRow label="Info hash" value={bt.infoHash} />
                                        <InfoRow
                                            label="Mode"
                                            value={
                                                bt.mode === 'multi'
                                                    ? 'multi-file'
                                                    : bt.mode === 'single'
                                                      ? 'single file'
                                                      : bt.mode
                                            }
                                        />
                                        <InfoRow label="State" value={bt.state} />
                                        <InfoRow
                                            label="Selection"
                                            value={
                                                bt.fileSelectionState === 'awaiting'
                                                    ? 'awaiting file selection'
                                                    : bt.fileSelectionState === 'ready'
                                                      ? 'ready'
                                                      : undefined
                                            }
                                        />
                                        <InfoRow
                                            label="Peers"
                                            value={
                                                Number(bt.numPeers) > 0
                                                    ? `${bt.numPeers} (${bt.numSeeds ?? 0} seeds)`
                                                    : undefined
                                            }
                                        />
                                        <InfoRow
                                            label="Upload"
                                            value={up > 0 ? `${fmtBytes(up)}/s` : undefined}
                                        />
                                        <InfoRow label="Availability" value={bt.availability} />
                                        <InfoRow
                                            label="Seeding"
                                            value={
                                                Number(bt.seedingTime) > 0
                                                    ? fmtDuration(Number(bt.seedingTime))
                                                    : undefined
                                            }
                                        />
                                    </InfoSection>
                                </Tabs.Panel>
                            )}

                            {item?.files && item.files.length > 0 && (
                                <Tabs.Panel
                                    id="files"
                                    className="mt-0 flex flex-col gap-4 p-0 outline-none"
                                >
                                    {item.files.length === 1 ? (
                                        <InfoSection title="File">
                                            <InfoRow
                                                label="Name"
                                                value={item.files[0].path?.split(/[\\/]/).pop()}
                                            />
                                            <InfoRow
                                                label="Size"
                                                value={fmtBytes(Number(item.files[0].length ?? 0))}
                                            />
                                            <InfoRow label="Path" value={item.files[0].path} />
                                        </InfoSection>
                                    ) : (
                                        <InfoSection title={`Files (${item.files.length})`}>
                                            {(() => {
                                                const rows: ReactNode[] = []
                                                const walk = (
                                                    node: FileTreeNode<
                                                        NonNullable<typeof item.files>[number]
                                                    >,
                                                    depth: number,
                                                ) => {
                                                    node.dirs.forEach((d) => {
                                                        rows.push(
                                                            <tr key={`d${depth}:${d.path}`}>
                                                                <td
                                                                    colSpan={2}
                                                                    className="pb-1 pt-2"
                                                                    style={{
                                                                        paddingLeft: depth * 16,
                                                                    }}
                                                                >
                                                                    <span className="inline-flex items-center gap-1.5 text-caption font-medium text-muted">
                                                                        <Folder
                                                                            width={12}
                                                                            height={12}
                                                                            className="shrink-0"
                                                                        />
                                                                        {d.name}
                                                                    </span>
                                                                </td>
                                                            </tr>,
                                                        )
                                                        walk(d, depth + 1)
                                                    })
                                                    for (const { file: f, name } of node.files) {
                                                        const flen = Number(f.length ?? 0)
                                                        const fdone = Number(f.completedLength ?? 0)
                                                        rows.push(
                                                            <tr
                                                                key={`${f.index}:${f.path}`}
                                                                className="border-b border-separator/40 last:border-b-0"
                                                            >
                                                                <td
                                                                    className="min-w-0 truncate py-1 pe-4 font-mono text-caption text-foreground-secondary"
                                                                    style={{
                                                                        paddingLeft: depth * 16,
                                                                    }}
                                                                    title={f.path}
                                                                >
                                                                    {name}
                                                                </td>
                                                                <td className="w-28 py-1 text-right font-mono text-caption tabular-nums text-muted">
                                                                    {bt && flen > 0
                                                                        ? `${fmtBytes(fdone)} / `
                                                                        : ''}
                                                                    {fmtBytes(flen)}
                                                                </td>
                                                            </tr>,
                                                        )
                                                    }
                                                }
                                                walk(buildFileTree(item.files), 0)
                                                return rows
                                            })()}
                                        </InfoSection>
                                    )}
                                </Tabs.Panel>
                            )}
                        </Tabs>

                        {stream?.warnings?.length ? (
                            <div className="flex flex-col gap-1">
                                {stream.warnings.map((w) => (
                                    <p key={w} className="text-meta text-muted">
                                        {w}
                                    </p>
                                ))}
                            </div>
                        ) : null}

                        {isError && item?.errorMessage && (
                            <StatusAlert status="danger" className="text-left">
                                <span title={item.errorMessage}>{item.errorMessage}</span>
                            </StatusAlert>
                        )}
                    </Drawer.Body>
                    <Drawer.Footer>
                        <div className="flex items-center gap-2">
                            {isActive && item && (
                                <Button
                                    variant="secondary"
                                    size="sm"
                                    className="gap-1.5"
                                    isDisabled={disabled || isProcessing}
                                    onPress={() => act(item.gid, 'pause')}
                                >
                                    <Pause width={13} height={13} />
                                    {pendingAction === 'pause'
                                        ? taskActionLabel(pendingAction)
                                        : 'Pause'}
                                </Button>
                            )}
                            {isPaused && item && (
                                <Button
                                    variant="secondary"
                                    size="sm"
                                    className="gap-1.5"
                                    isDisabled={disabled}
                                    onPress={() => act(item.gid, 'resume')}
                                >
                                    <Play width={13} height={13} />
                                    {pendingAction === 'resume'
                                        ? taskActionLabel(pendingAction)
                                        : 'Resume'}
                                </Button>
                            )}
                            {isError && item && (
                                <Button
                                    variant="secondary"
                                    size="sm"
                                    className="gap-1.5"
                                    isDisabled={disabled}
                                    onPress={() => act(item.gid, 'retry')}
                                >
                                    <ArrowRotateLeft width={13} height={13} />
                                    {pendingAction === 'retry'
                                        ? taskActionLabel(pendingAction)
                                        : 'Retry'}
                                </Button>
                            )}
                        </div>
                        {path && item && (
                            <Button
                                variant="primary"
                                size="sm"
                                className="ms-auto gap-1.5"
                                isDisabled={disabled}
                                onPress={() => act(item.gid, 'showFile')}
                            >
                                <FolderOpen width={14} height={14} />
                                Show in folder
                            </Button>
                        )}
                    </Drawer.Footer>
                </Drawer.Dialog>
            </Drawer.Content>
        </Drawer.Backdrop>
    )
}
