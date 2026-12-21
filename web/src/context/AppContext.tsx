import { createContext, useContext, type ReactNode } from 'react'
import { PanelLeft } from 'lucide-react'
import type { ResolvedTheme, ThemeMode } from '../theme'
import type { AppState, TranscriptPayload } from '../types'
import { IconButton } from '../components/ui'

export type StepProgress = {
  run_id: number
  step_index: number
  preview: string
}

export type AppContextValue = {
  state: AppState
  refresh: () => Promise<void>
  version: number
  toggleMenu: () => void
  theme: ThemeMode
  resolvedTheme: ResolvedTheme
  setTheme: (mode: ThemeMode) => void
  toggleTheme: () => void
  progress: Record<string, StepProgress>
  transcripts: Record<string, TranscriptPayload>
}

export const AppContext = createContext<AppContextValue>(null!)

export const useApp = () => useContext(AppContext)

export function Topbar({
  title,
  children,
  tools,
}: {
  title: string
  children?: ReactNode
  tools?: ReactNode
}) {
  const { toggleMenu } = useApp()
  return (
    <header className="topbar">
      <IconButton title="Toggle sidebar" icon={PanelLeft} click={toggleMenu} />
      <span className="divider" />
      <span className="page-title">{title}</span>
      {children}
      <div className="row tools">{tools}</div>
    </header>
  )
}
