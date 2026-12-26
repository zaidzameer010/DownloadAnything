import { useEffect, useState } from 'react'
import { getAppSettings, logError } from './tauri'
import type { Category } from './types'

export function useCategories(active: boolean): Category[] {
    const [cats, setCats] = useState<Category[]>([])
    useEffect(() => {
        if (!active) return
        let current = true
        getAppSettings()
            .then((s) => {
                if (current) setCats(s.categories ?? [])
            })
            .catch((e) => logError('categories load', e))
        return () => {
            current = false
        }
    }, [active])
    return cats
}
