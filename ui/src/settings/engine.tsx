import { Check, Copy, Eye, EyeSlash } from '@gravity-ui/icons'
import { Description, Label, toast } from '@heroui/react'
import { useState } from 'react'
import {
    Choice,
    ConfirmDialog,
    Field,
    Section,
    StatusLine,
    ToggleList,
    ToggleRow,
} from '../components/settings-form'
import { StatusAlert } from '../components/status-alert'
import { errMsg } from '../fmt'
import { numOpt, type SetField } from '../form'
import { IconBtn } from '../icon-btn'
import { logError, regenerateTokens } from '../tauri'
import type { AppSettings, EngineStatus, YtDlpInfo } from '../types'

export function EnginePane({
    draft,
    status,
    ytdlpInfo,
    setField,
    setDraft,
}: {
    draft: AppSettings | null
    status: EngineStatus | null
    ytdlpInfo: YtDlpInfo | null
    setField: SetField
    setDraft: (s: AppSettings | null) => void
}) {
    const [tokenCopied, setTokenCopied] = useState(false)
    const [tokenShown, setTokenShown] = useState(false)
    if (!draft) {
        return (
            <p className="py-6 text-center text-body text-muted">
                Settings unavailable. Reconnect to the engine and try again.
            </p>
        )
    }
    const regen = async () => {
        try {
            setDraft(await regenerateTokens())
            setTokenCopied(false)
        } catch (e) {
            logError('token rotate', e)
            toast.danger('Token rotation failed', { description: errMsg(e) })
        }
    }
    return (
        <div className="flex flex-col gap-12">
            <Section
                title="Engine & server"
                description="The local API the browser extension talks to."
            >
                <div className="surface-nested density-compact flex items-center justify-between gap-3 px-4 py-2.5">
                    <span className="text-meta font-medium text-foreground-secondary">
                        Backend status
                    </span>
                    {status && (
                        <StatusLine tone={status.running ? 'success' : 'danger'}>
                            {status.running ? `${status.version ?? 'yt-dlp'}` : 'offline'}
                        </StatusLine>
                    )}
                </div>
                {status?.error && <StatusAlert status="danger">{status.error}</StatusAlert>}

                <ToggleList>
                    <ToggleRow
                        label="Run engine at login"
                        hint="Starts the Python server and aria2 RPC in the background when you sign in. No window opens."
                        selected={!!draft.runOnStartup}
                        onChange={(v) => setField('runOnStartup', v)}
                    />
                </ToggleList>

                <Field
                    label="Extension API port"
                    type="number"
                    min={1}
                    max={65535}
                    width="w-full sm:w-48"
                    hint="The backend binds this port at startup — restart the app to apply."
                    value={draft.apiPort.toString()}
                    onChange={(v) => setField('apiPort', numOpt(v) ?? 16801)}
                />

                <div className="flex flex-col gap-1.5">
                    <Label>Extension token</Label>
                    <div className="flex flex-wrap items-center gap-2 sm:flex-nowrap">
                        <code className="flex h-9 min-w-0 flex-1 items-center truncate rounded-md border border-border bg-field px-3.5 font-mono text-meta text-foreground-secondary">
                            {tokenShown ? draft.apiToken : '••••••••••••••••'}
                        </code>
                        <IconBtn
                            size="md"
                            variant="secondary"
                            label={tokenShown ? 'Hide token' : 'Show token'}
                            onPress={() => setTokenShown((s) => !s)}
                        >
                            {tokenShown ? (
                                <EyeSlash width={14} height={14} />
                            ) : (
                                <Eye width={14} height={14} />
                            )}
                        </IconBtn>
                        <IconBtn
                            size="md"
                            variant="secondary"
                            label={tokenCopied ? 'Copied' : 'Copy token'}
                            onPress={() => {
                                navigator.clipboard.writeText(draft.apiToken)
                                setTokenCopied(true)
                                setTimeout(() => setTokenCopied(false), 1400)
                            }}
                            className={tokenCopied ? 'text-success' : ''}
                        >
                            {tokenCopied ? (
                                <Check width={14} height={14} />
                            ) : (
                                <Copy width={14} height={14} />
                            )}
                        </IconBtn>
                        <ConfirmDialog
                            trigger="Regenerate"
                            heading="Regenerate tokens?"
                            body="The extension paired with this app stops working until you paste the new token into its options page."
                            confirm="Regenerate"
                            onConfirm={regen}
                        />
                    </div>
                    <Description>
                        Paste into the DownloadAnything extension's options page.
                    </Description>
                </div>
            </Section>

            <Section
                title="aria2-next daemon"
                description="The persistent RPC downloader. Ports and state checkpoints."
            >
                <div className="surface-nested density-compact flex items-center justify-between gap-3 px-4 py-2.5">
                    <span className="text-meta font-medium text-foreground-secondary">
                        Daemon status
                    </span>
                    {ytdlpInfo && (
                        <StatusLine tone={ytdlpInfo.aria2NextAvailable ? 'success' : 'danger'}>
                            {ytdlpInfo.aria2NextRunning
                                ? `RPC active · :${ytdlpInfo.aria2NextRpcPort ?? draft.aria2RpcPort}`
                                : ytdlpInfo.aria2NextAvailable
                                  ? `Ready${ytdlpInfo.aria2NextVersion ? ` · v${ytdlpInfo.aria2NextVersion}` : ''}`
                                  : 'Binary not found'}
                        </StatusLine>
                    )}
                </div>
                <Field
                    label="aria2-next binary path"
                    value={draft.aria2NextPath ?? ''}
                    onChange={(v) => setField('aria2NextPath', v)}
                    placeholder="/path/to/aria2-next"
                    hint="Standalone aria2-next executable, distinct from legacy aria2c. Required for the aria2-next engine — there is no auto-detection."
                    mono
                />
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <Field
                        label="RPC listen port"
                        type="number"
                        min={1024}
                        max={65535}
                        value={(draft.aria2RpcPort ?? 16802).toString()}
                        onChange={(v) => setField('aria2RpcPort', numOpt(v) ?? 16802)}
                    />
                    <Field
                        label="State checkpoint (s)"
                        type="number"
                        min={1}
                        max={600}
                        value={(draft.aria2StateSaveInterval ?? 10).toString()}
                        onChange={(v) => setField('aria2StateSaveInterval', numOpt(v) ?? 10)}
                    />
                </div>
            </Section>

            <Section title="Transport security" description="TLS verification for every request.">
                <ToggleList>
                    <ToggleRow
                        label="Check TLS certificate"
                        hint="Verify peer certificate validity. Turning this off disables certificate checks."
                        selected={draft.checkCertificate}
                        onChange={(v) => setField('checkCertificate', v)}
                    />
                </ToggleList>
                {(draft.downloaderEngine ?? 'aria2_next') === 'aria2_next' && (
                    <Choice
                        label="Minimum TLS version"
                        width="w-full sm:w-60"
                        value={draft.aria2MinTlsVersion ?? 'TLSv1.2'}
                        onChange={(v) =>
                            setField('aria2MinTlsVersion', v as AppSettings['aria2MinTlsVersion'])
                        }
                        options={[
                            ['TLSv1.2', 'TLS 1.2 (recommended)'],
                            ['TLSv1.3', 'TLS 1.3 (strict)'],
                            ['TLSv1.1', 'TLS 1.1 (legacy)'],
                        ]}
                    />
                )}
            </Section>
        </div>
    )
}
