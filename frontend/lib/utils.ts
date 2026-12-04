import { clsx, type ClassValue } from "clsx"
import { twMerge } from "tailwind-merge"

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

/**
 * Backend risk scores are a 0-1 float (e.g. 0.3007). This renders them as a
 * 0-100 integer for display, e.g. "30/100". Returns null if score is nullish.
 */
export function formatRiskScore(score: number | null | undefined): string | null {
  if (score == null) return null
  return `${Math.round(score * 100)}/100`
}
