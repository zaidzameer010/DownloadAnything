import { TriangleExclamation } from '@gravity-ui/icons'
import { Alert } from '@heroui/react'
import type { ReactNode } from 'react'

/** Shared alert banner with consistent icon, title, and accessible wrap. */
export function StatusAlert({
    status,
    title,
    className = '',
    children,
}: {
    status: 'warning' | 'danger' | 'success'
    title?: ReactNode
    className?: string
    children: ReactNode
}) {
    return (
        <Alert status={status} className={className}>
            {status !== 'success' && (
                <Alert.Indicator>
                    <TriangleExclamation width={15} height={15} aria-hidden="true" />
                </Alert.Indicator>
            )}
            <Alert.Content>
                {title && <Alert.Title>{title}</Alert.Title>}
                <Alert.Description>{children}</Alert.Description>
            </Alert.Content>
        </Alert>
    )
}
