/** All/None bulk-selection pair shared by the playlist and torrent pickers. */

const BTN =
    'inline-flex h-7 min-w-10 items-center justify-center rounded-full px-2.5 text-caption font-medium text-muted transition-colors hover:bg-(--state-hover-bg) hover:text-foreground active:scale-[0.96]'

export function SelectAllButtons({ onAll }: { onAll: (all: boolean) => void }) {
    return (
        <div className="flex shrink-0 items-center gap-1">
            <button type="button" onClick={() => onAll(true)} className={BTN}>
                All
            </button>
            <button type="button" onClick={() => onAll(false)} className={BTN}>
                None
            </button>
        </div>
    )
}
