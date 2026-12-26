import { Choice, Field, Section, ToggleList, ToggleRow } from '../components/settings-form'
import { numOpt, type SetField } from '../form'
import type { AppSettings } from '../types'

export function TorrentsPane({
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
    if ((draft.downloaderEngine ?? 'aria2_next') !== 'aria2_next') {
        return (
            <p className="py-6 text-center text-body text-muted">
                Torrent settings apply to the aria2-next downloader. Switch the downloader engine
                under Downloads to configure them.
            </p>
        )
    }
    return (
        <div className="flex flex-col gap-12">
            <Section
                title="Seeding"
                description="How long finished torrents keep uploading and what they seed."
            >
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <Field
                        label="Seed ratio"
                        type="number"
                        min={0}
                        step={0.1}
                        value={(draft.btSeedRatio ?? 1).toString()}
                        onChange={(v) => setField('btSeedRatio', numOpt(v) ?? 1)}
                        hint="Stop after uploading this multiple. 0 = no limit."
                    />
                    <Field
                        label="Seed time (min)"
                        type="number"
                        min={0}
                        value={(draft.btSeedTime ?? 0).toString()}
                        onChange={(v) => setField('btSeedTime', numOpt(v) ?? 0)}
                        hint="0 = no time limit."
                    />
                </div>
                <ToggleList>
                    <ToggleRow
                        label="Super seeding"
                        hint="Send each piece once while seeding a new torrent."
                        selected={!!draft.btSuperSeeding}
                        onChange={(v) => setField('btSuperSeeding', v)}
                    />
                    <ToggleRow
                        label="Seed without hash check"
                        hint="Faster restarts, but existing data is shared without verifying it first."
                        selected={!!draft.btSeedUnverified}
                        onChange={(v) => setField('btSeedUnverified', v)}
                    />
                    <ToggleRow
                        label="Seeding doesn't use download slots"
                        hint="Finished torrents keep uploading without blocking queued downloads."
                        selected={!!draft.btDetachShareOnly}
                        onChange={(v) => setField('btDetachShareOnly', v)}
                    />
                </ToggleList>
            </Section>

            <Section
                title="Peers & discovery"
                description="Connection limits, reachability, and how peers are found."
            >
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <Field
                        label="Peers per torrent"
                        type="number"
                        min={0}
                        max={65535}
                        value={(draft.btMaxPeers ?? 100).toString()}
                        onChange={(v) => setField('btMaxPeers', numOpt(v) ?? 100)}
                        hint="0 = unlimited."
                    />
                    <Field
                        label="Total peer connections"
                        type="number"
                        min={1}
                        max={10000}
                        value={(draft.btMaxConnections ?? 500).toString()}
                        onChange={(v) => setField('btMaxConnections', numOpt(v) ?? 500)}
                        hint="Across every torrent."
                    />
                    <Field
                        label="Peer listen port"
                        type="number"
                        min={1}
                        max={65535}
                        value={(draft.btListenPort ?? 6881).toString()}
                        onChange={(v) => setField('btListenPort', numOpt(v) ?? 6881)}
                        hint="TCP and uTP port."
                    />
                    <Field
                        label="External port"
                        type="number"
                        min={0}
                        max={65535}
                        value={(draft.btExternalPort ?? 0).toString()}
                        onChange={(v) => setField('btExternalPort', numOpt(v) ?? 0)}
                        hint="Reported to trackers. 0 = use the listen port."
                    />
                </div>
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <Choice
                        label="Peer encryption"
                        value={draft.btEncryption ?? 'preferred'}
                        onChange={(v) => setField('btEncryption', v as AppSettings['btEncryption'])}
                        options={[
                            ['preferred', 'Preferred'],
                            ['required', 'Required'],
                            ['disabled', 'Disabled'],
                        ]}
                        hint="Required helps on networks that throttle BitTorrent."
                    />
                    <Choice
                        label="Peer transport"
                        value={draft.btTransport ?? 'both'}
                        onChange={(v) => setField('btTransport', v as AppSettings['btTransport'])}
                        options={[
                            ['both', 'TCP + uTP'],
                            ['tcp', 'TCP only'],
                            ['utp', 'uTP only'],
                        ]}
                        hint="TCP can help where uTP is throttled."
                    />
                </div>
                <Field
                    label="External IP"
                    value={draft.btExternalIp ?? ''}
                    onChange={(v) => setField('btExternalIp', v)}
                    placeholder="Auto-detect"
                    hint="Reported to trackers behind NAT or a VPN. Leave empty to auto-detect."
                    mono
                />
                <Field
                    label="Extra trackers"
                    value={draft.btTrackers ?? ''}
                    onChange={(v) => setField('btTrackers', v)}
                    placeholder="udp://tracker.example:6969,https://tracker.example/announce"
                    hint="Comma-separated tracker URIs added to every torrent."
                    mono
                />
                <ToggleList>
                    <ToggleRow
                        label="DHT"
                        hint="Find peers through the distributed hash table."
                        selected={draft.btEnableDht}
                        onChange={(v) => setField('btEnableDht', v)}
                    />
                    <ToggleRow
                        label="Peer exchange"
                        hint="Discover peers through connected peers."
                        selected={draft.btEnablePex}
                        onChange={(v) => setField('btEnablePex', v)}
                    />
                    <ToggleRow
                        label="Local peer discovery"
                        hint="Find peers on the local network."
                        selected={draft.btEnableLpd}
                        onChange={(v) => setField('btEnableLpd', v)}
                    />
                    <ToggleRow
                        label="Port mapping"
                        hint="Forward the listen port with UPnP/NAT-PMP so peers can connect to you."
                        selected={draft.btPortMapping}
                        onChange={(v) => setField('btPortMapping', v)}
                    />
                    <ToggleRow
                        label="Sequential download"
                        hint="Fetch pieces in order, with each file's first and last pieces first, so media can play while it downloads."
                        selected={draft.btSequential}
                        onChange={(v) => setField('btSequential', v)}
                    />
                </ToggleList>
            </Section>

            <Section
                title="Upload limits"
                description="Cap seeding bandwidth and the number of upload slots."
            >
                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <Field
                        label="Overall upload limit"
                        value={draft.aria2MaxOverallUploadLimit ?? '0'}
                        onChange={(v) => setField('aria2MaxOverallUploadLimit', v || '0')}
                        placeholder="0 (unlimited)"
                        hint="Bytes per second, e.g. 2M."
                        mono
                    />
                    <Field
                        label="Per-torrent upload limit"
                        value={draft.aria2MaxUploadLimit ?? '0'}
                        onChange={(v) => setField('aria2MaxUploadLimit', v || '0')}
                        placeholder="0 (unlimited)"
                        hint="Bytes per second, e.g. 512K."
                        mono
                    />
                    <Field
                        label="Upload slots"
                        type="number"
                        min={1}
                        max={1000}
                        value={(draft.btMaxUploads ?? 20).toString()}
                        onChange={(v) => setField('btMaxUploads', numOpt(v) ?? 20)}
                        hint="Upload connections across every torrent."
                    />
                    <Field
                        label="Upload slots per torrent"
                        type="number"
                        min={1}
                        max={1000}
                        value={(draft.btMaxUploadsPerTorrent ?? 4).toString()}
                        onChange={(v) => setField('btMaxUploadsPerTorrent', numOpt(v) ?? 4)}
                        hint="Upload connections for one torrent."
                    />
                </div>
                <ToggleList>
                    <ToggleRow
                        label="Count protocol overhead"
                        hint="Include BitTorrent protocol overhead in the upload limits."
                        selected={!!draft.btRateLimitOverhead}
                        onChange={(v) => setField('btRateLimitOverhead', v)}
                    />
                </ToggleList>
            </Section>
        </div>
    )
}
