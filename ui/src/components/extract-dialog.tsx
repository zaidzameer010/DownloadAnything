import { Button, Input, Label, Modal, TextField } from '@heroui/react'

export function ExtractDialog({
    raw,
    setRaw,
    busy,
    ready,
    run,
    open,
    setOpen,
}: {
    raw: string
    setRaw: (v: string) => void
    busy: boolean
    ready: boolean
    run: () => void
    open: boolean
    setOpen: (o: boolean) => void
}) {
    const go = () => {
        if (busy || !ready) return
        setOpen(false)
        run()
    }
    return (
        <Modal.Backdrop isOpen={open} onOpenChange={setOpen}>
            <Modal.Container>
                <Modal.Dialog className="sm:max-w-136">
                    <Modal.CloseTrigger />
                    <Modal.Header>
                        <Modal.Heading>Extract media</Modal.Heading>
                        <p className="max-w-[52ch] text-pretty text-meta leading-relaxed text-muted">
                            Paste a page, playlist, manifest, direct file, or magnet link. The probe
                            finds every selectable rendition before anything downloads.
                        </p>
                    </Modal.Header>
                    <Modal.Body className="flex flex-col">
                        <div className="surface-panel flex flex-col gap-3 p-4">
                            <TextField value={raw} onChange={setRaw} className="w-full">
                                <div className="flex items-center justify-between gap-3">
                                    <Label>Source URL</Label>
                                    <span className="font-mono text-caption text-muted">
                                        ↵ to extract
                                    </span>
                                </div>
                                <Input
                                    variant="secondary"
                                    autoFocus
                                    className="h-11 w-full px-3.5 font-mono text-meta"
                                    placeholder="https://example.com/watch?v=… or magnet:?xt=urn:btih:…"
                                    onKeyDown={(e) => {
                                        if (e.key === 'Enter') go()
                                    }}
                                />
                            </TextField>
                            <p className="font-mono text-caption text-muted">
                                Page · Playlist · HLS / DASH · Direct file · Magnet
                            </p>
                        </div>
                    </Modal.Body>
                    <Modal.Footer className="justify-between gap-3">
                        <span className="text-meta text-muted">
                            {ready ? 'Ready to extract' : 'Paste a URL above'}
                        </span>
                        <div className="flex items-center gap-2">
                            <Button slot="close" size="sm" variant="secondary">
                                Cancel
                            </Button>
                            <Button
                                size="sm"
                                variant="primary"
                                onPress={go}
                                isDisabled={busy || !ready}
                            >
                                {busy ? 'Extracting…' : 'Extract'}
                            </Button>
                        </div>
                    </Modal.Footer>
                </Modal.Dialog>
            </Modal.Container>
        </Modal.Backdrop>
    )
}
