import { Choice, Field, Section, StatusLine } from '../components/settings-form'
import { numOpt, type SetField } from '../form'
import type { AppSettings, YtDlpInfo } from '../types'

export function ExtractionPane({
    draft,
    setField,
    ytdlpInfo,
}: {
    draft: AppSettings | null
    setField: SetField
    ytdlpInfo: YtDlpInfo | null
}) {
    return (
        <div className="flex flex-col gap-12">
            <Section
                title="Extractor pipeline"
                description="yt-dlp first, then the custom page extractor, then extension-sniffed URLs."
            >
                <Choice
                    label="YouTube player client"
                    value={draft?.playerClient ?? 'default'}
                    onChange={(v) => setField('playerClient', v as AppSettings['playerClient'])}
                    options={[
                        ['default', 'Default (tv_samsung, visionos, web)'],
                        ['web', 'Web (desktop browser)'],
                        ['web_safari', 'Web Safari'],
                        ['web_embedded', 'Web Embedded (age-gate workaround)'],
                        ['android', 'Android (direct streams, high speed)'],
                        ['android_vr', 'Android VR'],
                        ['ios', 'iOS (clean mobile streams)'],
                        ['visionos', 'visionOS'],
                        ['tv', 'TV'],
                        ['tv_samsung', 'TV Samsung'],
                        ['tv_simply', 'TV Simply'],
                        ['mweb', 'Mobile Web'],
                    ]}
                />

                {ytdlpInfo && (
                    <div className="surface-nested density-compact flex flex-col gap-2.5 p-4">
                        <div className="flex items-center justify-between gap-3">
                            <span className="text-meta font-medium text-foreground-secondary">
                                Detected binaries
                            </span>
                            <StatusLine tone={ytdlpInfo.ffmpegAvailable ? 'success' : 'danger'}>
                                {ytdlpInfo.ffmpegAvailable ? 'Ready' : 'Unavailable'}
                            </StatusLine>
                        </div>
                        <dl className="grid grid-cols-[88px_minmax(0,1fr)] gap-x-3 gap-y-1.5 font-mono text-caption">
                            {ytdlpInfo.ytdlpPath && (
                                <>
                                    <dt className="text-muted">yt-dlp</dt>
                                    <dd
                                        className="truncate text-foreground-secondary"
                                        title={ytdlpInfo.ytdlpPath}
                                    >
                                        {ytdlpInfo.ytdlpPath}
                                    </dd>
                                </>
                            )}
                            {ytdlpInfo.ffmpegPath && (
                                <>
                                    <dt className="text-muted">ffmpeg</dt>
                                    <dd
                                        className="truncate text-foreground-secondary"
                                        title={ytdlpInfo.ffmpegPath}
                                    >
                                        {ytdlpInfo.ffmpegPath}
                                    </dd>
                                </>
                            )}
                            {ytdlpInfo.aria2NextPath && (
                                <>
                                    <dt className="text-muted">aria2-next</dt>
                                    <dd
                                        className="truncate text-foreground-secondary"
                                        title={ytdlpInfo.aria2NextPath}
                                    >
                                        {ytdlpInfo.aria2NextVersion
                                            ? `v${ytdlpInfo.aria2NextVersion} · `
                                            : ''}
                                        {ytdlpInfo.aria2NextPath}
                                    </dd>
                                </>
                            )}
                        </dl>
                    </div>
                )}

                <Field
                    label="ffmpeg path override"
                    value={draft?.ffmpegPath ?? ''}
                    onChange={(v) => setField('ffmpegPath', v)}
                    placeholder="Auto-detected"
                    mono
                />
            </Section>

            <Section
                title="Network & authentication"
                description="Cookies for private or age-gated pages, plus request timeouts."
            >
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <Field
                        label="Cookies file"
                        value={draft?.cookiesFile ?? ''}
                        onChange={(v) => setField('cookiesFile', v)}
                        placeholder="/path/to/cookies.txt"
                        hint="Netscape-format cookies file."
                        mono
                    />
                    <Choice
                        label="Cookies from browser"
                        value={draft?.cookiesBrowser ?? 'off'}
                        onChange={(v) => setField('cookiesBrowser', v)}
                        options={[
                            ['off', 'Off'],
                            ['chrome', 'Chrome'],
                            ['firefox', 'Firefox'],
                            ['safari', 'Safari'],
                            ['edge', 'Edge'],
                            ['brave', 'Brave'],
                            ['chromium', 'Chromium'],
                            ['opera', 'Opera'],
                            ['vivaldi', 'Vivaldi'],
                            ['whale', 'Whale'],
                        ]}
                        hint="Read cookies directly from the browser's local store."
                    />
                </div>
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <Field
                        label="Timeout (s)"
                        type="number"
                        min={1}
                        value={(draft?.timeoutSecs ?? 30).toString()}
                        onChange={(v) => {
                            const n = numOpt(v)
                            if (n !== undefined) setField('timeoutSecs', n)
                        }}
                    />
                    <Field
                        label="Retries"
                        type="number"
                        min={0}
                        value={(draft?.retries ?? 3).toString()}
                        onChange={(v) => {
                            const n = numOpt(v)
                            if (n !== undefined) setField('retries', n)
                        }}
                    />
                </div>
            </Section>
        </div>
    )
}
