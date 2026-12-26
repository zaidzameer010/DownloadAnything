import { Button, Modal, toast } from '@heroui/react'
import { useState } from 'react'
import {
    type ConflictAction,
    checkDownloadRequests,
    type DownloadConflict,
    resolveDownloadConflicts,
} from './download-conflicts'
import { errMsg } from './fmt'
import { addDownload, checkDownloadName } from './tauri'
import type { DownloadReq } from './types'

export function useDownloadSubmission({
    onAdded,
    successMessage,
    successDescription,
}: {
    onAdded?: () => void
    successMessage?: string
    successDescription?: string
} = {}) {
    const [inFlight, setInFlight] = useState(0)
    const [pending, setPending] = useState<{
        conflicts: DownloadConflict[]
        batch: boolean
    } | null>(null)
    const busy = inFlight > 0 || pending !== null

    const submit = async (requests: DownloadReq[], batch: boolean) => {
        if (!batch && requests.length === 1) {
            await addDownload(requests[0])
            if (successMessage)
                toast.success(
                    successMessage,
                    successDescription ? { description: successDescription } : undefined,
                )
            onAdded?.()
            return
        }
        if (!requests.length) return
        const results = await Promise.allSettled(requests.map(addDownload))
        const failed = results.filter((r) => r.status === 'rejected')
        const succeeded = results.length - failed.length
        if (failed.length) {
            toast.danger(
                succeeded > 0
                    ? `${succeeded} added · ${failed.length} failed`
                    : `${failed.length} download${failed.length === 1 ? '' : 's'} failed`,
                {
                    description:
                        failed[0].status === 'rejected' ? errMsg(failed[0].reason) : undefined,
                },
            )
        }
        // A partial batch still closes the sheet: the successful items are
        // already in the list, and keeping the sheet open invites resubmitting
        // them as duplicates.
        if (succeeded > 0) onAdded?.()
    }

    const download = async (request: DownloadReq | DownloadReq[]) => {
        if (busy) return
        setInFlight((n) => n + 1)
        try {
            const batch = Array.isArray(request)
            const { ready, conflicts } = await checkDownloadRequests(
                batch ? request : [request],
                checkDownloadName,
            )
            if (conflicts.length) setPending({ conflicts, batch })
            await submit(ready, batch)
        } catch (e) {
            toast.danger('Download failed', { description: errMsg(e) })
        } finally {
            setInFlight((n) => n - 1)
        }
    }

    const onConflict = async (action: ConflictAction) => {
        const current = pending
        setPending(null)
        if (!current || action === 'cancel') return
        setInFlight((n) => n + 1)
        try {
            await submit(resolveDownloadConflicts(current.conflicts, action), current.batch)
        } catch (e) {
            toast.danger('Download failed', { description: errMsg(e) })
        } finally {
            setInFlight((n) => n - 1)
        }
    }

    const names =
        pending?.conflicts.map(
            ({ req }) =>
                (req.kind === 'file' ? req.filename : undefined) ??
                req.filenameHint ??
                req.url ??
                '',
        ) ?? []
    const dir = pending?.conflicts[0]?.check.dir

    return {
        busy,
        download,
        conflictDialog: (
            <Modal.Backdrop
                isOpen={!!pending}
                onOpenChange={(o) => !o && void onConflict('cancel')}
            >
                <Modal.Container>
                    <Modal.Dialog className="sm:max-w-104">
                        <Modal.CloseTrigger />
                        <Modal.Header>
                            <Modal.Heading>File already exists</Modal.Heading>
                        </Modal.Header>
                        <Modal.Body>
                            <p className="text-pretty text-body leading-relaxed text-muted">
                                {names.length === 1
                                    ? 'This name is already taken'
                                    : `${names.length} names are already taken`}
                                {dir ? ` in ${dir}` : ''}:
                            </p>
                            <ul className="surface-panel density-compact mt-3 flex max-h-36 flex-col gap-1 overflow-y-auto px-3 py-2.5 font-mono text-caption text-foreground-secondary">
                                {names.map((n, index) => (
                                    // biome-ignore lint/suspicious/noArrayIndexKey: the list is static and names may repeat
                                    <li key={`${index}:${n}`} className="truncate" title={n}>
                                        {n}
                                    </li>
                                ))}
                            </ul>
                        </Modal.Body>
                        <Modal.Footer className="justify-end gap-2 border-t border-separator">
                            <Button
                                variant="secondary"
                                size="sm"
                                onPress={() => void onConflict('cancel')}
                            >
                                Cancel
                            </Button>
                            <Button
                                variant="secondary"
                                size="sm"
                                onPress={() => void onConflict('rename')}
                            >
                                Rename
                            </Button>
                            <Button
                                variant="danger"
                                size="sm"
                                onPress={() => void onConflict('override')}
                            >
                                Replace
                            </Button>
                        </Modal.Footer>
                    </Modal.Dialog>
                </Modal.Container>
            </Modal.Backdrop>
        ),
    }
}
