import { Plus, TrashBin } from '@gravity-ui/icons'
import { Button, Input, TextField } from '@heroui/react'
import { Section } from '../components/settings-form'
import type { SetField } from '../form'
import { IconBtn } from '../icon-btn'
import type { AppSettings, Category } from '../types'

export function OutputPane({ draft, setField }: { draft: AppSettings | null; setField: SetField }) {
    if (!draft) {
        return (
            <p className="py-6 text-center text-body text-muted">
                Settings unavailable. Reconnect to the engine and try again.
            </p>
        )
    }
    return (
        <div className="flex flex-col gap-12">
            <CategoriesSection draft={draft} setField={setField} />
        </div>
    )
}

function CategoriesSection({ draft, setField }: { draft: AppSettings; setField: SetField }) {
    const cats = draft.categories ?? []
    const setCats = (next: Category[]) => setField('categories', next)
    const update = (i: number, patch: Partial<Category>) =>
        setCats(cats.map((c, j) => (j === i ? { ...c, ...patch } : c)))
    return (
        <Section
            title="Output categories"
            description="Named output folders offered in the download dialog. Downloads with no category go to your Downloads folder."
        >
            {cats.length > 0 && (
                <div className="surface-nested density-compact flex flex-col divide-y divide-separator overflow-hidden">
                    <div className="hidden items-center gap-3 px-3.5 py-2 sm:grid sm:grid-cols-[180px_minmax(0,1fr)_32px]">
                        <span className="eyebrow">Name</span>
                        <span className="eyebrow">Folder path</span>
                        <span aria-hidden="true" />
                    </div>
                    {cats.map((c, i) => (
                        <div
                            // biome-ignore lint/suspicious/noArrayIndexKey: rows have no id yet; stable ids land with the settings schema
                            key={i}
                            className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-2 px-3.5 py-2.5 sm:grid-cols-[180px_minmax(0,1fr)_32px] sm:py-2"
                        >
                            <TextField
                                aria-label="Category name"
                                value={c.name}
                                onChange={(v) => update(i, { name: v })}
                                className="col-span-2 min-w-0 sm:col-span-1"
                            >
                                <Input
                                    variant="secondary"
                                    className="w-full"
                                    placeholder="Category name"
                                />
                            </TextField>
                            <TextField
                                aria-label="Category folder"
                                value={c.path}
                                onChange={(v) => update(i, { path: v })}
                                className="min-w-0"
                            >
                                <Input
                                    variant="secondary"
                                    className="w-full font-mono text-meta"
                                    placeholder="/path/to/folder"
                                />
                            </TextField>
                            <IconBtn
                                label="Remove category"
                                danger
                                onPress={() => setCats(cats.filter((_, j) => j !== i))}
                            >
                                <TrashBin width={14} height={14} />
                            </IconBtn>
                        </div>
                    ))}
                </div>
            )}
            {cats.length === 0 && (
                <p className="text-meta text-muted">
                    No categories yet. Downloads land in your Downloads folder.
                </p>
            )}
            <Button
                variant="secondary"
                size="sm"
                className="w-fit gap-1.5"
                onPress={() => setCats([...cats, { name: '', path: '' }])}
            >
                <Plus width={12} height={12} aria-hidden="true" />
                <span>Add category</span>
            </Button>
        </Section>
    )
}
