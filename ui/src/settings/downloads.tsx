import { Plus, TrashBin } from '@gravity-ui/icons'
import { Button, Input, Switch, TextField } from '@heroui/react'
import { Choice, Field, Section } from '../components/settings-form'
import { numOpt, type SetField } from '../form'
import { IconBtn } from '../icon-btn'
import type { AppSettings, SiteRule } from '../types'

export function DownloadsPane({
    draft,
    setField,
}: {
    draft: AppSettings | null
    setField: SetField
}) {
    if (!draft) {
        return (
            <p className="py-6 text-center text-body text-muted">
                Settings unavailable. Reconnect to the engine and try again.
            </p>
        )
    }
    const isAria2 = (draft.downloaderEngine ?? 'aria2_next') === 'aria2_next'
    return (
        <div className="flex flex-col gap-12">
            <Section title="Downloader engine" description="What yt-dlp hands finished streams to.">
                <Choice
                    label="External downloader"
                    value={draft.downloaderEngine ?? 'aria2_next'}
                    onChange={(v) =>
                        setField('downloaderEngine', v as AppSettings['downloaderEngine'])
                    }
                    options={[
                        ['aria2_next', 'aria2-next (WebSocket RPC)'],
                        ['ytdlp', 'yt-dlp native downloader'],
                    ]}
                    hint="aria2-next handles HTTP(S) range splitting, HLS, DASH, and media collections."
                />
            </Section>

            <Section title="Concurrency" description="How many tasks run at once.">
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <Field
                        label="Concurrent downloads"
                        type="number"
                        min={1}
                        max={16}
                        value={draft.maxConcurrentDownloads.toString()}
                        onChange={(v) => setField('maxConcurrentDownloads', numOpt(v) ?? 4)}
                        hint="Extra downloads wait in the queue."
                    />
                </div>
            </Section>

            {isAria2 && (
                <Section
                    title="Connections & segmentation"
                    description="How aria2-next splits a file across connections."
                >
                    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                        <Field
                            label="Connections per download"
                            type="number"
                            min={1}
                            max={256}
                            value={(draft.aria2Split ?? 16).toString()}
                            onChange={(v) => setField('aria2Split', numOpt(v) ?? 64)}
                            hint="Range connections per HTTP(S) file."
                        />
                        <Field
                            label="Max connections per host"
                            type="number"
                            min={1}
                            max={256}
                            value={(draft.aria2MaxConnectionPerServer ?? 16).toString()}
                            onChange={(v) =>
                                setField('aria2MaxConnectionPerServer', numOpt(v) ?? 64)
                            }
                            hint="Parallel connections to one origin."
                        />
                        <Field
                            label="Minimum split size"
                            value={draft.aria2MinSplitSize ?? '1M'}
                            onChange={(v) => setField('aria2MinSplitSize', v || '1M')}
                            placeholder="1M"
                            hint="Smallest range worth a new connection."
                            mono
                        />
                        <Choice
                            label="Disk file allocation"
                            value={draft.aria2FileAllocation ?? 'none'}
                            onChange={(v) =>
                                setField(
                                    'aria2FileAllocation',
                                    v as AppSettings['aria2FileAllocation'],
                                )
                            }
                            options={[
                                ['none', 'None (sparse, instant start)'],
                                ['falloc', 'falloc (fast reservation)'],
                                ['prealloc', 'preallocate space'],
                                ['trunc', 'trunc (truncate to length)'],
                            ]}
                        />
                    </div>
                </Section>
            )}

            {isAria2 && <SiteRulesSection draft={draft} setField={setField} />}

            {isAria2 && (
                <Section
                    title="Speed & retries"
                    description="Bandwidth caps and the retry backoff floor."
                >
                    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                        <Field
                            label="Overall speed limit"
                            value={draft.aria2MaxOverallDownloadLimit ?? '0'}
                            onChange={(v) => setField('aria2MaxOverallDownloadLimit', v || '0')}
                            placeholder="0 (unlimited)"
                            hint="Bytes per second, e.g. 20M."
                            mono
                        />
                        <Field
                            label="Per-task speed limit"
                            value={draft.aria2MaxDownloadLimit ?? '0'}
                            onChange={(v) => setField('aria2MaxDownloadLimit', v || '0')}
                            placeholder="0 (unlimited)"
                            hint="Bytes per second, e.g. 5M."
                            mono
                        />
                        <Field
                            label="Lowest speed limit"
                            value={draft.aria2LowestSpeedLimit ?? '0'}
                            onChange={(v) => setField('aria2LowestSpeedLimit', v || '0')}
                            placeholder="0 (off)"
                            hint="Abort below this rate, e.g. 64K."
                            mono
                        />
                        <Field
                            label="Retry wait (s)"
                            type="number"
                            min={0}
                            max={600}
                            value={(draft.aria2RetryWait ?? 0).toString()}
                            onChange={(v) => setField('aria2RetryWait', numOpt(v) ?? 0)}
                            hint="0 uses automatic backoff."
                        />
                    </div>
                </Section>
            )}
        </div>
    )
}

function SiteRulesSection({ draft, setField }: { draft: AppSettings; setField: SetField }) {
    const rules = draft.siteRules ?? []
    const setRules = (next: SiteRule[]) => setField('siteRules', next)
    const update = (i: number, patch: Partial<SiteRule>) =>
        setRules(rules.map((rule, j) => (j === i ? { ...rule, ...patch } : rule)))
    return (
        <Section
            title="Per-site connection limits"
            description="Cap connections for hosts that reject parallel downloads. A pattern without * matches the domain and its subdomains; the strictest matching rule wins."
        >
            {rules.length > 0 && (
                <div className="surface-nested density-compact flex flex-col divide-y divide-separator overflow-hidden">
                    <div className="hidden items-center gap-3 px-3.5 py-2 sm:grid sm:grid-cols-[44px_minmax(0,1fr)_128px_32px]">
                        <span className="eyebrow">On</span>
                        <span className="eyebrow">Host pattern</span>
                        <span className="eyebrow">Connections</span>
                        <span aria-hidden="true" />
                    </div>
                    {rules.map((rule, i) => (
                        <div
                            // biome-ignore lint/suspicious/noArrayIndexKey: rows have no id yet; stable ids land with the settings schema
                            key={i}
                            className="grid grid-cols-[44px_minmax(0,1fr)_auto] items-center gap-x-3 gap-y-2 px-3.5 py-2.5 sm:grid-cols-[44px_minmax(0,1fr)_128px_32px] sm:py-2"
                        >
                            <Switch
                                aria-label="Rule enabled"
                                isSelected={rule.enabled}
                                onChange={(v) => update(i, { enabled: v })}
                            >
                                <Switch.Content>
                                    <Switch.Control>
                                        <Switch.Thumb />
                                    </Switch.Control>
                                </Switch.Content>
                            </Switch>
                            <TextField
                                aria-label="Host pattern"
                                value={rule.hostPattern}
                                onChange={(v) => update(i, { hostPattern: v })}
                                className="col-span-2 min-w-0 sm:col-span-1"
                            >
                                <Input
                                    variant="secondary"
                                    className="w-full"
                                    placeholder="example.com or *.example.com"
                                />
                            </TextField>
                            <TextField
                                aria-label="Connections per server"
                                value={
                                    rule.maxConnectionPerServer
                                        ? String(rule.maxConnectionPerServer)
                                        : ''
                                }
                                onChange={(v) =>
                                    update(i, { maxConnectionPerServer: numOpt(v) ?? 0 })
                                }
                                className="col-start-2 min-w-0 sm:col-start-auto"
                            >
                                <Input
                                    variant="secondary"
                                    type="number"
                                    min={1}
                                    max={256}
                                    className="w-full tabular-nums"
                                    placeholder="Max (8)"
                                />
                            </TextField>
                            <IconBtn
                                label="Remove site rule"
                                danger
                                onPress={() => setRules(rules.filter((_, j) => j !== i))}
                                className="col-start-3 sm:col-start-auto"
                            >
                                <TrashBin width={14} height={14} />
                            </IconBtn>
                        </div>
                    ))}
                </div>
            )}
            {rules.length === 0 && (
                <p className="text-meta text-muted">
                    No per-site limits. Every host uses the connection settings above.
                </p>
            )}
            <Button
                variant="secondary"
                size="sm"
                className="w-fit gap-1.5"
                onPress={() =>
                    setRules([
                        ...rules,
                        { enabled: true, hostPattern: '', maxConnectionPerServer: 8 },
                    ])
                }
            >
                <Plus width={12} height={12} aria-hidden="true" />
                <span>Add site rule</span>
            </Button>
        </Section>
    )
}
