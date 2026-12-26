import type { CSSProperties, ReactNode } from 'react'
import { type TaskAction, taskActionLabel } from '../status'
import { taskState } from '../tasks'
import type { DownloadInfo } from '../types'

/** One status dot + label pair — the shared markup behind task rows and
 *  settings banners. `tone` is a CSS color value. */
export function StatusMark({
    tone,
    dataTone = 'neutral',
    title,
    className = '',
    children,
}: {
    tone: string
    dataTone?: 'neutral' | 'attention' | 'error'
    title?: string
    className?: string
    children: ReactNode
}) {
    return (
        <span
            className={`status-mark ${className}`}
            data-tone={dataTone}
            style={{ '--status-tone': tone } as CSSProperties}
            title={title}
        >
            <span className="status-mark__dot" style={{ color: tone }} aria-hidden="true" />
            <span className="status-mark__label truncate">{children}</span>
        </span>
    )
}

export function TaskStatusMark({
    d,
    pendingAction,
    className = '',
}: {
    d: DownloadInfo
    pendingAction?: TaskAction
    className?: string
}) {
    const state = taskState(d)
    const label = pendingAction ? taskActionLabel(pendingAction) : state.label
    return (
        <StatusMark
            tone={state.tone}
            dataTone={state.error ? 'error' : state.attention ? 'attention' : 'neutral'}
            title={label}
            className={className}
        >
            {label}
        </StatusMark>
    )
}
