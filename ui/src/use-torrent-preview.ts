import { useEffect, useRef, useState } from 'react'
import { errMsg } from './fmt'
import { inspectTorrent } from './tauri'
import type { TorrentPreview } from './types'
import { useSelection } from './use-selection'

export function useTorrentPreview(source: Parameters<typeof inspectTorrent>[0] | null) {
    const [preview, setPreview] = useState<TorrentPreview | null>(null)
    const [error, setError] = useState('')
    const selection = useSelection((preview?.files ?? []).map((f) => Number(f.index)))
    const { setPicked } = selection
    const { url, data, referer, contexts } = source ?? {}
    const enabled = source !== null
    // Contexts are replayed headers, not torrent identity — a parent render
    // that recreates the array must not re-inspect and reset the user's picks.
    const contextsRef = useRef(contexts)
    useEffect(() => {
        contextsRef.current = contexts
    })

    useEffect(() => {
        if (!enabled) return
        let dead = false
        inspectTorrent(data ? { data } : { url, referer, contexts: contextsRef.current })
            .then((p) => {
                if (dead) return
                setPreview(p)
                setPicked(new Set((p.files ?? []).map((f) => Number(f.index))))
            })
            .catch((e) => !dead && setError(errMsg(e)))
        return () => {
            dead = true
        }
    }, [enabled, url, data, referer, setPicked])

    return { preview, error, ...selection }
}
