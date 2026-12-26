/** Settings-form helpers: the field setter type and the numeric parser. */

import type { AppSettings } from './types'

export type SetField = <K extends keyof AppSettings>(k: K, v: AppSettings[K]) => void

/** Numeric field parser — empty clears to undefined, invalid input never
 *  propagates NaN into settings (JSON would serialize it as null). */
export const numOpt = (v: string) => {
    if (v === '') return undefined
    const n = Number(v)
    return Number.isFinite(n) ? n : undefined
}
