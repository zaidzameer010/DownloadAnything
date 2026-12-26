import { useState } from 'react'
import { pickMany, toggleIndex } from './files'

export function useSelection(
    indices: number[],
    initialPicked: Set<number> | null | (() => Set<number>) = null,
) {
    const [selection, setPicked] = useState<Set<number> | null>(initialPicked)
    const picked = selection ?? new Set(indices)

    const toggle = (index: number) => setPicked((prev) => toggleIndex(prev ?? picked, index))
    const toggleDir = (indices: number[], select: boolean) =>
        setPicked((prev) => pickMany(prev ?? picked, indices, select))
    const setAll = (select: boolean) => setPicked(select ? new Set(indices) : new Set())

    return { picked, setPicked, toggle, toggleDir, setAll }
}
