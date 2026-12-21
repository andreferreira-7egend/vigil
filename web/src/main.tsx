import { useCallback, useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import {
  Box,
  Cable,
  ChevronRight,
  Inbox,
  KeyRound,
  Moon,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Settings,
  Settings2,
  SquareActivity,
  Sun,
  Workflow as WorkflowIcon,
} from 'lucide-react'

import './styles/tokens.css'
import './styles/layout.css'
import './styles/components.css'
import './styles/canvas.css'
import './styles/transcript.css'
import './styles/responsive.css'

import { api, decodeWorkflow, navigate, notify } from './api'
import { Action, Dialog, IconButton, Notices } from './components/ui'
import { AppContext, type StepProgress } from './context/AppContext'
import { EnvironmentPage } from './pages/EnvironmentPage'
import { InboxPage } from './pages/InboxPage'
import { ModelsPage } from './pages/ModelsPage'
import { RunsPage } from './pages/RunsPage'
import { SettingsPage } from './pages/SettingsPage'
import { SourcesPage } from './pages/SourcesPage'
import { useTheme } from './theme'
import type { AppCounts, AppState, TranscriptPayload } from './types'
import { WorkflowsPage } from './workflow/Editor'

const PAGES = {
  inbox: { title: 'Inbox', icon: Inbox },
  workflows: { title: 'Workflows', icon: WorkflowIcon },
  runs: { title: 'Runs', icon: SquareActivity },
  sources: { title: 'Sources', icon: Cable },
  models: { title: 'Models', icon: Box },
  environment: { title: 'Environment', icon: KeyRound },
  settings: { title: 'Settings', icon: Settings },
}

type Page = keyof typeof PAGES

function App() {
  const [state, setState] = useState<AppState>()
  const [error, setError] = useState('')
  const [offline, setOffline] = useState(false)
  const [progress, setProgress] = useState<Record<string, StepProgress>>({})
  const [transcripts, setTranscripts] = useState<Record<string, TranscriptPayload>>({})
  const [version, setVersion] = useState(0)
  const [hash, setHash] = useState(location.hash.slice(1))
  const [menuOpen, setMenuOpen] = useState(false)
  const [pollModal, setPollModal] = useState(false)
  const { mode: theme, resolved: resolvedTheme, setMode: setTheme, toggle: toggleTheme } =
    useTheme()

  const [path, id = ''] = hash.split('/')
  const page: Page = Object.hasOwn(PAGES, path) ? (path as Page) : 'workflows'
  const seqRef = useRef(0)

  const refresh = useCallback(async () => {
    const req = ++seqRef.current
    const data = await api<AppState>('state')
    if (req === seqRef.current) {
      setError('')
      setState({
        ...data,
        workflows: (data.workflows || []).map(decodeWorkflow),
      })
      setVersion((n) => n + 1)
    }
  }, [])

  useEffect(() => {
    function syncHash() {
      setHash(location.hash.slice(1))
      setMenuOpen(false)
    }
    window.addEventListener('hashchange', syncHash)

    let timer = 0
    let needsFull = false

    const loadFull = () =>
      refresh().catch((err) => setError(err instanceof Error ? err.message : String(err)))

    const loadCounts = async () => {
      const current = seqRef.current
      try {
        const counts = await api<AppCounts>('counts')
        if (current === seqRef.current) {
          setState((s) => (s ? { ...s, counts } : s))
          setVersion((n) => n + 1)
        }
      } catch {
        setOffline(true)
      }
    }

    const schedule = (full = false) => {
      needsFull ||= full
      if (!timer) {
        timer = window.setTimeout(() => {
          timer = 0
          if (needsFull) loadFull()
          else loadCounts()
          needsFull = false
        }, 160)
      }
    }

    loadFull()

    const stream = new EventSource('/api/stream?compact=1')
    stream.onopen = () => {
      setOffline(false)
      schedule(true)
    }
    stream.onerror = () => setOffline(true)
    stream.addEventListener('workflows_updated', () => schedule(true))
    stream.addEventListener('events_updated', () => schedule())
    stream.addEventListener('run_updated', () => schedule())
    stream.addEventListener('poll_status', (e) => {
      try {
        const poller = JSON.parse((e as MessageEvent).data)
        setState((s) => (s ? { ...s, poller } : s))
      } catch {
        // ignore malformed frame
      }
    })
    stream.addEventListener('step_progress', (e) => {
      try {
        const payload: StepProgress = JSON.parse((e as MessageEvent).data)
        const key = `${payload.run_id}:${payload.step_index}`
        setProgress((prev) => ({
          ...Object.fromEntries(Object.entries(prev).slice(-99)),
          [key]: payload,
        }))
      } catch {
        // ignore malformed frame
      }
    })
    stream.addEventListener('step_activity', (e) => {
      try {
        const data = JSON.parse((e as MessageEvent).data) as {
          run_id: number
          step_index: number
          transcript: TranscriptPayload
        }
        const key = `${data.run_id}:${data.step_index}`
        setTranscripts((prev) => ({
          ...Object.fromEntries(Object.entries(prev).slice(-49)),
          [key]: data.transcript,
        }))
      } catch {
        // ignore malformed frame
      }
    })

    return () => {
      clearTimeout(timer)
      window.removeEventListener('hashchange', syncHash)
      stream.close()
    }
  }, [refresh])

  if (!state) {
    return (
      <div className="empty">
        {error ? (
          <>
            <p className="alert">{error}</p>
            <button type="button" onClick={() => location.reload()}>
              Reconnect
            </button>
          </>
        ) : (
          <span className="loader" />
        )}
      </div>
    )
  }

  const { poller, counts, settings, source_schemas } = state
  const activeSources = source_schemas.filter((s) => Boolean(settings.sources[s.name]?.enabled))
  const enabledSources = activeSources.filter((s) => !s.push)
  const listening = activeSources.filter((s) => s.push && !state.source_errors[s.name])

  const renderNav = (keys: Page[]) =>
    keys.map((key) => {
      const { title, icon: Icon } = PAGES[key]
      const count =
        key === 'inbox' ? counts.inbox : key === 'runs' ? counts.active_runs : 0
      return (
        <div key={key} className={'navitem ' + (key === page ? 'active' : '')}>
          <a
            href={'#' + key}
            aria-current={key === page ? 'page' : undefined}
            onClick={() => setMenuOpen(false)}
          >
            <Icon />
            {title}
            {count > 0 && <span className="count">{count}</span>}
          </a>
          {key === 'workflows' && (
            <IconButton
              title="New workflow"
              icon={Plus}
              click={() => {
                navigate('workflows/new')
                setMenuOpen(false)
              }}
            />
          )}
        </div>
      )
    })

  const togglePolling = async () => {
    await api('poller/toggle', { enabled: !poller.auto_enabled })
    setPollModal(false)
    await refresh()
  }

  const pollNow = async () => {
    const res = await api<{ started: boolean }>('poll', {})
    notify(res.started ? 'Checking enabled sources' : 'Already polling')
    setPollModal(false)
  }

  const hasError =
    Object.keys(state.source_errors).length > 0 ||
    Boolean(poller.last_error) ||
    Object.values(poller.last_summary.sources || {}).some((s) => Boolean(s.error))

  return (
    <AppContext.Provider
      value={{
        state,
        refresh,
        progress,
        transcripts,
        version,
        toggleMenu: () => setMenuOpen((open) => !open),
        theme,
        resolvedTheme,
        setTheme,
        toggleTheme,
      }}
    >
      <div className={'app ' + (menuOpen ? 'menu-toggle' : '')}>
        <button
          type="button"
          className="scrim"
          onClick={() => setMenuOpen(false)}
          aria-label="Close sidebar"
        />

        <aside className="sidebar">
          <div className="brand-bar">
            <a className="brand" href="#workflows">
              <img src="/static/mark.svg" alt="" />
              Vigil
            </a>
            <IconButton
              icon={resolvedTheme === 'dark' ? Sun : Moon}
              title={resolvedTheme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
              click={toggleTheme}
            />
          </div>
          <nav>
            {renderNav(['inbox', 'workflows', 'runs'])}
            <div className="side-label">Configuration</div>
            {renderNav(['sources', 'models', 'environment'])}
          </nav>

          <div className="side-bottom">
            {renderNav(['settings'])}
            <div className="poll-card">
              <div className="row">
                <i
                  className={
                    'dot ' +
                    (offline || hasError
                      ? 'red'
                      : poller.auto_enabled || poller.is_polling || listening.length
                        ? 'green'
                        : '')
                  }
                />
                <b>
                  {offline
                    ? 'Reconnecting'
                    : poller.is_polling
                      ? 'Polling…'
                      : hasError
                        ? 'Check sources'
                        : poller.auto_enabled
                          ? 'Polling active'
                          : listening.length && !enabledSources.length
                            ? 'Listening'
                            : 'Polling paused'}
                </b>
                <IconButton
                  title="Polling controls"
                  icon={Settings2}
                  click={() => setPollModal(true)}
                />
              </div>
              <small>
                {enabledSources.length
                  ? `${enabledSources.length} enabled · Every ${poller.interval_seconds}s${
                      listening.length ? ' · Listening' : ''
                    }`
                  : listening.length
                    ? 'Listening for messages'
                    : activeSources.length
                      ? 'Check settings in Sources'
                      : 'No sources enabled'}
              </small>
              <Action
                className="poll-now"
                run={enabledSources.length ? pollNow : async () => navigate('sources')}
                disabled={poller.is_polling}
              >
                {enabledSources.length ? (
                  <>
                    <RefreshCw />
                    Poll now
                  </>
                ) : (
                  <>
                    <Cable />
                    {activeSources.length ? 'Manage sources' : 'Set up sources'}
                  </>
                )}
              </Action>
            </div>
          </div>
        </aside>

        <main>
          {page === 'workflows' ? (
            <WorkflowsPage id={id} />
          ) : page === 'runs' ? (
            <RunsPage id={id} />
          ) : page === 'inbox' ? (
            <InboxPage id={id} />
          ) : page === 'sources' ? (
            <SourcesPage />
          ) : page === 'models' ? (
            <ModelsPage />
          ) : page === 'environment' ? (
            <EnvironmentPage />
          ) : (
            <SettingsPage />
          )}
        </main>

        {pollModal && (
          <Dialog
            title="Polling controls"
            close={() => setPollModal(false)}
            footer={
              <>
                <button
                  type="button"
                  onClick={() => {
                    setPollModal(false)
                    navigate('settings')
                  }}
                >
                  Edit schedule <ChevronRight />
                </button>
                <Action
                  disabled={!enabledSources.length && !poller.auto_enabled}
                  run={togglePolling}
                >
                  {poller.auto_enabled ? <Pause /> : <Play />}
                  {poller.auto_enabled ? 'Pause polling' : 'Start polling'}
                </Action>
              </>
            }
          >
            <div className="stack">
              <p>
                Check {enabledSources.length || 'no'} enabled{' '}
                {enabledSources.length === 1 ? 'source' : 'sources'} every {poller.interval_seconds}{' '}
                seconds. New items follow each source’s trigger rule.
              </p>
              {poller.last_error && <div className="alert">{poller.last_error}</div>}
              {listening.map((src) => (
                <p key={src.name}>{src.label} listens independently of polling.</p>
              ))}
              {enabledSources.map((src) => {
                const summary = poller.last_summary.sources?.[src.name]
                return (
                  <div key={src.name}>
                    <b>{src.label}</b>
                    <p>
                      {summary?.error ?? `${summary?.inserted ?? 0} new items on last poll`}
                    </p>
                  </div>
                )
              })}
            </div>
          </Dialog>
        )}

        <Notices />
      </div>
    </AppContext.Provider>
  )
}

createRoot(document.getElementById('root')!).render(<App />)
