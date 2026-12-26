/** The incoming-download sheet: a Chrome download the extension cancelled,
 *  shown as-is (name, size, type, danger verdict) with one confirm button. */

import { ArrowDownToLine, ChevronDown, Magnet } from '@gravity-ui/icons'
import { Button, Disclosure, Modal, Spinner } from '@heroui/react'
import { useState } from 'react'
import { useDownloadSubmission } from '../download-submission'
import { fileNameFromUrl, formatSelection } from '../files'
import { describeFile, interceptKind, isMediaFile } from '../filter'
import { fmtBytes } from '../fmt'
import { isTorrentDownload } from '../torrents'
import type { ChromeDownloadMeta, DownloadReq, RequestContext } from '../types'
import { useCategories } from '../use-categories'
import { useTorrentPreview } from '../use-torrent-preview'
import { CategorySelect } from './categories'
import { StatusAlert } from './status-alert'
import { Tag } from './tag'
import { TorrentFileList } from './torrent'

const DANGER_COPY: Record<string, string> = {
    uncommon: 'files like this are rarely downloaded',
    potentiallyUnwanted: 'it may be unwanted software',
    unwanted: 'it may be unwanted software',
    file: 'it may harm your computer',
    content: 'its contents may be harmful',
    url: 'its source looks suspicious',
    host: 'its host looks suspicious',
    passwordProtected: "it's password-protected, so Chrome couldn't check it",
    sensitiveDataWarning: 'it may contain sensitive data',
    sensitiveDataBlock: 'Chrome blocked it over sensitive data',
    blockedTooLarge: 'it was too large for Chrome to check',
    accountCompromise: 'its source may be compromised',
    asyncScanning: 'Chrome is still checking it',
    asyncPasswordScanning: 'Chrome is still checking it',
    promptForScanning: "Chrome hasn't checked it yet",
    promptForLocalPasswordScanning: "Chrome hasn't checked it yet",
    deepScannedFailed: "Chrome couldn't finish checking it",
}

function urlHost(url: string): string {
    try {
        return new URL(url).hostname.replace(/^www\./, '')
    } catch {
        return ''
    }
}

export function InterceptModal({
    job,
    onClose,
}: {
    job: { dl: ChromeDownloadMeta; referer?: string; contexts?: RequestContext[] } | null
    onClose: () => void
}) {
    const { busy, download, conflictDialog } = useDownloadSubmission({
        onAdded: onClose,
    })
    const [cat, setCat] = useState('')
    const cats = useCategories(!!job)
    const dl = job?.dl
    const url = dl ? dl.finalUrl || dl.url : ''
    const name = dl?.name || fileNameFromUrl(url)
    const size =
        dl?.fileSize && dl.fileSize > 0
            ? dl.fileSize
            : dl?.totalBytes && dl.totalBytes > 0
              ? dl.totalBytes
              : undefined
    const risky = dl?.danger && dl.danger !== 'safe' && dl.danger !== 'accepted'
    const torrent = dl ? isTorrentDownload(dl) : false
    const kind = dl ? (torrent ? { label: 'Torrent', Icon: Magnet } : describeFile(dl)) : null
    const host = urlHost(url)
    const fromHost = urlHost(job?.referer || dl?.referrer || '')
    const {
        preview,
        error: torrentErr,
        picked,
        toggle,
        toggleDir,
        setAll,
    } = useTorrentPreview(
        torrent
            ? {
                  url,
                  referer: job?.referer,
                  contexts: job?.contexts,
              }
            : null,
    )

    const buildInterceptReq = (): DownloadReq | null => {
        if (!dl) return null
        if (torrent) {
            return {
                url,
                kind: 'torrent',
                torrent: preview?.torrent,
                filenameHint: preview?.name,
                selectFiles: formatSelection([...picked]),
                referer: job?.referer || dl.referrer || undefined,
                category: cat || undefined,
                createdAt: Math.floor(Date.now() / 1000),
            }
        }
        return {
            kind: 'file',
            url,
            media: interceptKind(dl),
            filename: name || undefined,
            postprocess: isMediaFile(dl),
            referer: job?.referer || dl.referrer || undefined,
            expectedSize: size,
            createdAt: Math.floor(Date.now() / 1000),
            contexts: job?.contexts,
            category: cat || undefined,
        }
    }

    const displayName = torrent && preview ? preview.name : name
    const meta = torrent
        ? [
              preview
                  ? `${(preview.files ?? []).length} file${(preview.files ?? []).length === 1 ? '' : 's'}`
                  : 'reading torrent…',
              preview ? fmtBytes(Number(preview.totalLength ?? 0)) : '',
              host,
          ].filter(Boolean)
        : [size ? fmtBytes(size) : 'Size unknown', kind?.label, host].filter(Boolean)

    const from = job?.referer || dl?.referrer
    const danger = dl?.danger
    const details: [string, string][] = dl
        ? [
              ['URL', url],
              dl.mime ? ['Type', dl.mime] : null,
              from ? ['From', from] : null,
              dl.startTime ? ['Started', new Date(dl.startTime).toLocaleString()] : null,
              risky && danger ? ['Flag', danger] : null,
              dl.incognito ? ['Incognito', 'yes'] : null,
          ].filter((r): r is [string, string] => r !== null)
        : []

    return (
        <>
            <Modal.Backdrop
                isOpen={!!job}
                isDismissable={false}
                onOpenChange={(o) => !o && onClose()}
            >
                <Modal.Container>
                    <Modal.Dialog className="sm:max-w-130">
                        <Modal.CloseTrigger />
                        <Modal.Header>
                            <Modal.Heading>Incoming download</Modal.Heading>
                        </Modal.Header>
                        <Modal.Body className="flex flex-col gap-4 overflow-y-auto">
                            {dl && kind && (
                                <>
                                    <div className="surface-panel flex items-start gap-3 p-3.5">
                                        <div className="surface-nested flex size-11 shrink-0 items-center justify-center text-muted">
                                            <kind.Icon width={18} height={18} aria-hidden="true" />
                                        </div>
                                        <div className="flex min-w-0 flex-1 flex-col gap-1">
                                            <div className="flex items-start justify-between gap-2">
                                                <p className="line-clamp-2 break-all text-body font-medium text-foreground">
                                                    {displayName || 'Unnamed file'}
                                                </p>
                                                {dl.ext && (
                                                    <Tag className="font-mono uppercase">
                                                        {dl.ext}
                                                    </Tag>
                                                )}
                                            </div>
                                            <p className="font-mono text-caption tabular-nums text-muted">
                                                {meta.join(' · ')}
                                                {fromHost && fromHost !== host
                                                    ? ` · via ${fromHost}`
                                                    : ''}
                                            </p>
                                        </div>
                                    </div>
                                    {torrent && torrentErr && (
                                        <StatusAlert status="danger" className="rise-in">
                                            <span title={torrentErr}>{torrentErr}</span>
                                        </StatusAlert>
                                    )}
                                    {torrent && !torrentErr && !preview && (
                                        <div className="flex items-center gap-2 text-meta text-muted">
                                            <Spinner size="sm" />
                                            Reading torrent…
                                        </div>
                                    )}
                                    {torrent && preview && (
                                        <TorrentFileList
                                            files={preview.files ?? []}
                                            picked={picked}
                                            onToggle={toggle}
                                            onToggleDir={toggleDir}
                                            onAll={setAll}
                                        />
                                    )}
                                    {risky && danger && (
                                        <StatusAlert status="danger" className="rise-in">
                                            Chrome flagged this download:{' '}
                                            {DANGER_COPY[danger] ?? 'it may not be safe'}.
                                        </StatusAlert>
                                    )}
                                    <Disclosure className="density-compact w-full">
                                        <Disclosure.Heading>
                                            <Disclosure.Trigger className="flex h-8 items-center gap-1.5 rounded-full px-3 text-meta font-medium text-muted transition-colors hover:bg-(--state-hover-bg) hover:text-foreground">
                                                <span>Details</span>
                                                <Disclosure.Indicator>
                                                    <ChevronDown width={13} height={13} />
                                                </Disclosure.Indicator>
                                            </Disclosure.Trigger>
                                        </Disclosure.Heading>
                                        <Disclosure.Content>
                                            <Disclosure.Body className="pt-2">
                                                <div className="surface-panel flex flex-col gap-1.5 p-3.5">
                                                    {details.map(([k, v]) => (
                                                        <div
                                                            key={k}
                                                            className="grid grid-cols-[4.5rem_minmax(0,1fr)] gap-3 text-caption"
                                                        >
                                                            <span className="text-muted">{k}</span>
                                                            <span className="min-w-0 wrap-break-word font-mono text-foreground-secondary">
                                                                {v}
                                                            </span>
                                                        </div>
                                                    ))}
                                                </div>
                                            </Disclosure.Body>
                                        </Disclosure.Content>
                                    </Disclosure>
                                </>
                            )}
                        </Modal.Body>
                        <Modal.Footer className="justify-between gap-2.5 border-t border-separator pt-4">
                            <CategorySelect cats={cats} value={cat} onChange={setCat} />
                            <Button
                                variant="primary"
                                size="sm"
                                className="gap-2"
                                isDisabled={busy || (torrent && (!preview || picked.size === 0))}
                                onPress={() => {
                                    const req = buildInterceptReq()
                                    if (req) void download(req)
                                }}
                            >
                                <ArrowDownToLine width={14} height={14} />
                                {busy ? 'Adding…' : torrent ? 'Add torrent' : 'Download'}
                            </Button>
                        </Modal.Footer>
                    </Modal.Dialog>
                </Modal.Container>
            </Modal.Backdrop>
            {conflictDialog}
        </>
    )
}
