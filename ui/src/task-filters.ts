import { isActiveStatus, isDoneStatus } from './status'
import { isFailed } from './tasks'
import type { DownloadInfo } from './types'

type TaskFilter = {
    id: string
    label: string
    matches: (task: DownloadInfo) => boolean
}

export const TASK_FILTERS: readonly TaskFilter[] = [
    { id: 'all', label: 'All', matches: () => true },
    { id: 'active', label: 'Active', matches: (d) => isActiveStatus(d.status) },
    { id: 'completed', label: 'Completed', matches: (d) => isDoneStatus(d.status) },
    { id: 'paused', label: 'Paused', matches: (d) => d.status === 'paused' },
    { id: 'failed', label: 'Failed', matches: isFailed },
]
