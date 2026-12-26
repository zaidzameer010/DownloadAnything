/** Form primitives shared by every settings pane. */

import {
    AlertDialog,
    Button,
    Description,
    Input,
    Label,
    ListBox,
    Select,
    Switch,
    TextField,
} from '@heroui/react'
import { StatusMark } from './task-status'

export function Section({
    title,
    description,
    children,
}: {
    title: string
    description?: string
    children: React.ReactNode
}) {
    return (
        <section className="settings-section">
            <div className="flex flex-col gap-1.5">
                <h2 className="text-title font-semibold text-foreground">{title}</h2>
                {description && (
                    <p className="max-w-[38ch] text-pretty text-meta leading-relaxed text-muted">
                        {description}
                    </p>
                )}
            </div>
            <div className="surface-panel flex min-w-0 flex-col gap-5 p-4 sm:p-5">{children}</div>
        </section>
    )
}

type Option = readonly [id: string, label: string]

export function Choice({
    label,
    value,
    onChange,
    options,
    hint,
    disabled = false,
    width = 'w-full',
}: {
    label: string
    value: string
    onChange: (v: string) => void
    options: ReadonlyArray<Option>
    hint?: string
    disabled?: boolean
    width?: string
}) {
    return (
        <div className={`flex flex-col gap-1.5 ${width}`}>
            <Label>{label}</Label>
            <Select
                aria-label={label}
                variant="secondary"
                fullWidth
                value={value}
                isDisabled={disabled}
                onChange={(k) => onChange(String(k))}
            >
                <Select.Trigger>
                    <Select.Value />
                    <Select.Indicator />
                </Select.Trigger>
                <Select.Popover>
                    <ListBox>
                        {options.map(([id, text]) => (
                            <ListBox.Item key={id} id={id} textValue={text}>
                                {text}
                                <ListBox.ItemIndicator />
                            </ListBox.Item>
                        ))}
                    </ListBox>
                </Select.Popover>
            </Select>
            {hint && <Description>{hint}</Description>}
        </div>
    )
}

export function Field({
    label,
    value,
    onChange,
    hint,
    placeholder,
    mono,
    type,
    min,
    max,
    step,
    width = 'w-full',
}: {
    label: string
    value: string
    onChange: (v: string) => void
    hint?: string
    placeholder?: string
    mono?: boolean
    type?: 'text' | 'number'
    min?: number
    max?: number
    step?: number
    width?: string
}) {
    return (
        <TextField value={value} onChange={onChange} className={width}>
            <Label>{label}</Label>
            <Input
                variant="secondary"
                type={type}
                min={min}
                max={max}
                step={step}
                placeholder={placeholder}
                className={`w-full ${mono ? 'font-mono text-meta' : ''} ${type === 'number' ? 'font-mono tabular-nums' : ''}`}
            />
            {hint && <Description>{hint}</Description>}
        </TextField>
    )
}

export function ToggleRow({
    label,
    hint,
    selected,
    onChange,
}: {
    label: string
    hint: string
    selected: boolean
    onChange: (v: boolean) => void
}) {
    return (
        <Switch
            aria-label={label}
            isSelected={selected}
            onChange={onChange}
            className="flex-row-reverse items-start justify-between gap-6 py-3"
        >
            <Switch.Content className="mt-0.5 shrink-0">
                <Switch.Control>
                    <Switch.Thumb />
                </Switch.Control>
            </Switch.Content>
            <div className="min-w-0 flex-1">
                <span className="block text-body font-medium text-foreground">{label}</span>
                <Description className="mt-0.5 text-pretty text-meta leading-relaxed text-muted">
                    {hint}
                </Description>
            </div>
        </Switch>
    )
}

export function ToggleList({ children }: { children: React.ReactNode }) {
    return (
        <div className="surface-nested flex flex-col divide-y divide-separator px-4">
            {children}
        </div>
    )
}

const STATUS_TONE = {
    success: 'var(--success)',
    warning: 'var(--warning)',
    danger: 'var(--danger)',
} as const

export function StatusLine({
    tone = 'success',
    children,
}: {
    tone?: keyof typeof STATUS_TONE
    children: React.ReactNode
}) {
    return (
        <StatusMark tone={STATUS_TONE[tone]} dataTone={tone === 'danger' ? 'error' : 'neutral'}>
            {children}
        </StatusMark>
    )
}

export function ConfirmDialog({
    trigger,
    heading,
    body,
    confirm,
    onConfirm,
}: {
    trigger: string
    heading: string
    body: string
    confirm: string
    onConfirm: () => void
}) {
    return (
        <AlertDialog>
            <Button variant="secondary" size="sm">
                {trigger}
            </Button>
            <AlertDialog.Backdrop>
                <AlertDialog.Container>
                    <AlertDialog.Dialog className="sm:max-w-100">
                        <AlertDialog.CloseTrigger />
                        <AlertDialog.Header>
                            <AlertDialog.Icon status="warning" />
                            <AlertDialog.Heading>{heading}</AlertDialog.Heading>
                        </AlertDialog.Header>
                        <AlertDialog.Body>
                            <p className="text-pretty text-body text-muted">{body}</p>
                        </AlertDialog.Body>
                        <AlertDialog.Footer>
                            <Button slot="close" variant="secondary" size="sm">
                                Cancel
                            </Button>
                            <Button slot="close" variant="danger" size="sm" onPress={onConfirm}>
                                {confirm}
                            </Button>
                        </AlertDialog.Footer>
                    </AlertDialog.Dialog>
                </AlertDialog.Container>
            </AlertDialog.Backdrop>
        </AlertDialog>
    )
}
