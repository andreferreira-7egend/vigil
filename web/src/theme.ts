import { useCallback, useEffect, useState } from 'react'

export type ThemeMode = 'system' | 'light' | 'dark'
export type ResolvedTheme = 'light' | 'dark'

const STORAGE_KEY = 'vigil-theme'
const DARK_QUERY = '(prefers-color-scheme: dark)'

function isThemeMode(value: string | null): value is ThemeMode {
  return value === 'system' || value === 'light' || value === 'dark'
}

export function readThemeMode(): ThemeMode {
  try {
    const stored = localStorage.getItem(STORAGE_KEY)
    return isThemeMode(stored) ? stored : 'system'
  } catch {
    return 'system'
  }
}

export function resolveTheme(mode: ThemeMode): ResolvedTheme {
  if (mode === 'light' || mode === 'dark') return mode
  return window.matchMedia?.(DARK_QUERY).matches ? 'dark' : 'light'
}

export function applyTheme(mode: ThemeMode): ResolvedTheme {
  const resolved = resolveTheme(mode)
  document.documentElement.dataset.theme = resolved
  return resolved
}

export function useTheme() {
  const [mode, setModeState] = useState<ThemeMode>(readThemeMode)
  const [resolved, setResolved] = useState<ResolvedTheme>(() => applyTheme(readThemeMode()))

  const setMode = useCallback((next: ThemeMode) => {
    setModeState(next)
    try {
      localStorage.setItem(STORAGE_KEY, next)
    } catch {
      // ignore storage failures in restricted contexts
    }
    setResolved(applyTheme(next))
  }, [])

  const toggle = useCallback(() => {
    setMode(resolved === 'dark' ? 'light' : 'dark')
  }, [resolved, setMode])

  useEffect(() => {
    setResolved(applyTheme(mode))
    const media = window.matchMedia?.(DARK_QUERY)
    const onMediaChange = () => {
      if (mode === 'system') setResolved(applyTheme('system'))
    }
    const onStorage = (e: StorageEvent) => {
      if (e.key === STORAGE_KEY) {
        const next = readThemeMode()
        setModeState(next)
        setResolved(applyTheme(next))
      }
    }
    media?.addEventListener('change', onMediaChange)
    window.addEventListener('storage', onStorage)
    return () => {
      media?.removeEventListener('change', onMediaChange)
      window.removeEventListener('storage', onStorage)
    }
  }, [mode])

  return { mode, resolved, setMode, toggle }
}
