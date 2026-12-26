/** One vocabulary for task states and control verbs.
 *
 *  The backend spells these in `downloadanything/constants.py`; a state the
 *  UI guesses at here would silently fall out of every filter, so the sets
 *  below are the only place they are enumerated. */

export type TaskStatus =
    | 'waiting'
    | 'active'
    | 'paused'
    | 'complete'
    | 'error'
    | 'removed'
    | 'postprocessing'
    /** Payload done, aria2 still seeding — counted as completed. */
    | 'seeding'
    /** Magnet parked until the user picks files. */
    | 'selecting'

/** A task that is running or about to run — the Active filter's set. */
const ACTIVE: ReadonlySet<TaskStatus> = new Set([
    'active',
    'waiting',
    'postprocessing',
    'selecting',
])

/** Payload finished — done everywhere, seeding included. */
const DONE: ReadonlySet<TaskStatus> = new Set(['complete', 'seeding'])

export function isActiveStatus(status: TaskStatus): boolean {
    return ACTIVE.has(status)
}

export function isDoneStatus(status: TaskStatus): boolean {
    return DONE.has(status)
}

export function isLiveStatus(status: TaskStatus): boolean {
    return ACTIVE.has(status) || status === 'seeding'
}

/** One playlist entry's state — waiting → active → complete/error. */
export type PlaylistItemStatus = 'waiting' | 'active' | 'complete' | 'error'

/** Control verbs the UI sends to `download_control`. */
export type TaskAction =
    'pause' | 'pauseAll' | 'resume' | 'unpauseAll' | 'retry' | 'showFile' | 'remove' | 'purge'

export type TaskUiAction = TaskAction | 'info' | 'selectFiles'
export type PendingTaskActions = Readonly<Partial<Record<string, TaskAction>>>

export function taskActionLabel(action: TaskAction): string {
    switch (action) {
        case 'pause':
        case 'pauseAll':
            return 'Pausing...'
        case 'resume':
        case 'unpauseAll':
            return 'Resuming...'
        case 'retry':
            return 'Retrying...'
        case 'remove':
        case 'purge':
            return 'Removing...'
        default:
            return 'Working...'
    }
}
