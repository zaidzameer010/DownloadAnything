import { Choice, Section, ToggleList, ToggleRow } from '../components/settings-form'
import type { SetField } from '../form'
import type { AppSettings } from '../types'

export function MediaPane({ draft, setField }: { draft: AppSettings | null; setField: SetField }) {
    if (!draft) {
        return (
            <p className="py-6 text-center text-body text-muted">
                Settings unavailable. Reconnect to the engine and try again.
            </p>
        )
    }
    return (
        <div className="flex flex-col gap-12">
            <Section
                title="Media container"
                description="Container and metadata written into finished files."
            >
                <Choice
                    label="Output format"
                    value={draft.mediaFormat === 'mkv' ? 'mkv' : 'mp4'}
                    onChange={(v) => setField('mediaFormat', v === 'mkv' ? 'mkv' : 'mp4')}
                    options={[
                        ['mp4', 'MP4 (broadest compatibility)'],
                        ['mkv', 'MKV (all codecs, multi-track)'],
                    ]}
                />
                <ToggleList>
                    <ToggleRow
                        label="Embed thumbnail"
                        hint="Save cover art inside the finished file."
                        selected={draft.embedThumbnail}
                        onChange={(v) => setField('embedThumbnail', v)}
                    />
                    <ToggleRow
                        label="Embed subtitles"
                        hint="Mux subtitle and caption streams into the container."
                        selected={draft.embedSubtitles}
                        onChange={(v) => setField('embedSubtitles', v)}
                    />
                    <ToggleRow
                        label="Embed metadata"
                        hint="Write title, uploader, date, and source tags."
                        selected={draft.embedMetadata}
                        onChange={(v) => setField('embedMetadata', v)}
                    />
                    <ToggleRow
                        label="Embed chapters"
                        hint="Add chapter markers when the page provides them."
                        selected={draft.embedChapters}
                        onChange={(v) => setField('embedChapters', v)}
                    />
                </ToggleList>
            </Section>
        </div>
    )
}
