import type { DownloadReq, NameCheck } from './types'

export type DownloadConflict = { req: DownloadReq; check: NameCheck }
export type ConflictAction = 'cancel' | 'rename' | 'override'

export async function checkDownloadRequests(
    requests: DownloadReq[],
    checkName: (req: DownloadReq) => Promise<NameCheck>,
): Promise<{ ready: DownloadReq[]; conflicts: DownloadConflict[] }> {
    const checks = await Promise.all(
        requests.map((req) => (req.kind === 'torrent' ? null : checkName(req).catch(() => null))),
    )
    const ready: DownloadReq[] = []
    const conflicts: DownloadConflict[] = []
    requests.forEach((req, i) => {
        const check = checks[i]
        if (check?.conflict) conflicts.push({ req, check })
        else ready.push(req)
    })
    return { ready, conflicts }
}

export function resolveDownloadConflicts(
    conflicts: DownloadConflict[],
    action: ConflictAction,
): DownloadReq[] {
    if (action === 'cancel') return []
    return conflicts.map(({ req, check }) => {
        if (action === 'override') return { ...req, overwrite: true }
        if (action === 'rename' && check.suggested) {
            return req.kind === 'file' && req.filename
                ? { ...req, filename: check.suggested }
                : { ...req, filenameHint: check.suggested }
        }
        return req
    })
}
