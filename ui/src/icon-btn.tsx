import { Button, Tooltip } from '@heroui/react'

/** Icon-only button paired with a keyboard/pointer tooltip. */
export function IconBtn({
    label,
    onPress,
    isDisabled,
    size = 'sm',
    variant = 'ghost',
    danger = false,
    className = '',
    children,
}: {
    label: string
    onPress?: () => void
    isDisabled?: boolean
    size?: 'sm' | 'md'
    variant?: 'ghost' | 'secondary'
    danger?: boolean
    className?: string
    children: React.ReactNode
}) {
    return (
        <Tooltip delay={400} closeDelay={0}>
            <Button
                isIconOnly
                variant={variant}
                size={size}
                aria-label={label}
                isDisabled={isDisabled}
                onPress={onPress}
                className={`${danger ? 'hover:bg-danger-soft hover:text-danger-soft-foreground' : ''} ${className}`}
            >
                {children}
            </Button>
            <Tooltip.Content>{label}</Tooltip.Content>
        </Tooltip>
    )
}
