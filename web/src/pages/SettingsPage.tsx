import { useEffect, useState } from 'react'
import { FileCode2, Monitor, Moon, Sun } from 'lucide-react'
import { api, fail, notify, updateConfig } from '../api'
import { Action, Field, NumberBox } from '../components/ui'
import { Topbar, useApp } from '../context/AppContext'
import type { ThemeMode } from '../theme'

const THEME_OPTIONS: { value: ThemeMode; label: string; icon: typeof Monitor }[] = [
  { value: 'system', label: 'System', icon: Monitor },
  { value: 'light', label: 'Light', icon: Sun },
  { value: 'dark', label: 'Dark', icon: Moon },
]

export function SettingsPage() {
  const { state, refresh, theme, setTheme } = useApp()
  const { server } = state.settings
  const [interval, setIntervalSeconds] = useState(server.poll_interval_seconds)
  const [parallel, setParallel] = useState(server.max_parallel_runs)
  const [rawToml, setRawToml] = useState('')
  const [rawOpen, setRawOpen] = useState(false)

  useEffect(() => {
    setIntervalSeconds(server.poll_interval_seconds)
    setParallel(server.max_parallel_runs)
  }, [server.poll_interval_seconds, server.max_parallel_runs])

  useEffect(() => {
    if (!rawOpen) return
    api<{ raw_toml: string }>('config')
      .then((res) => setRawToml(res.raw_toml))
      .catch(fail)
  }, [rawOpen, state.settings])

  async function saveGeneral() {
    await updateConfig({
      server: {
        poll_interval_seconds: interval,
        max_parallel_runs: parallel,
      },
    })
    await refresh()
    notify('Settings saved')
  }

  return (
    <>
      <Topbar title="Settings" />
      <div className="page-scroll">
        <div className="page">
          <div>
            <h1>Settings</h1>
            <p>Control appearance, polling frequency, concurrency limits, and local workspace files.</p>
          </div>

          <section className="card padded row between wrap">
            <div className="stack tight">
              <h4>Appearance</h4>
              <small>Match your operating system or lock Vigil to light or dark mode.</small>
            </div>
            <div className="segmented" role="radiogroup" aria-label="Theme">
              {THEME_OPTIONS.map(({ value, label, icon: Icon }) => (
                <button
                  key={value}
                  type="button"
                  role="radio"
                  aria-checked={theme === value}
                  className={theme === value ? 'active' : ''}
                  onClick={() => setTheme(value)}
                >
                  <Icon size={14} />
                  {label}
                </button>
              ))}
            </div>
          </section>

          <section className="card padded stack">
            <div className="row">
              <Field
                label="Poll interval (seconds)"
                hint="How frequently enabled sources are checked while polling is active."
              >
                <NumberBox value={interval} min={5} onChange={setIntervalSeconds} />
              </Field>
              <Field
                label="Max parallel runs"
                hint="Automatic workflow runs queued above this cap start as soon as a slot frees up."
              >
                <NumberBox value={parallel} min={1} max={32} onChange={setParallel} />
              </Field>
            </div>
            <div className="row between">
              <span />
              <Action run={saveGeneral}>Save settings</Action>
            </div>
          </section>

          <section className="card padded stack slim">
            <h4>Workspace paths</h4>
            <div className="kv">
              <code>config.toml</code>
              <span>{state.config_path}</span>
            </div>
            <div className="kv">
              <code>secrets/.env</code>
              <span>{state.env_path}</span>
            </div>
            <div className="kv">
              <code>data_dir</code>
              <span>{state.settings.data_dir}</span>
            </div>
          </section>

          <details
            open={rawOpen}
            onToggle={(e) => setRawOpen((e.currentTarget as HTMLDetailsElement).open)}
          >
            <summary>
              <FileCode2 />
              Advanced: raw config.toml
            </summary>
            <div className="stack">
              <p>
                Direct TOML editing for power users. The server validates syntax and model references
                before saving.
              </p>
              <textarea
                rows={12}
                className="prompt"
                aria-label="Raw config.toml"
                value={rawToml}
                onChange={(e) => setRawToml(e.target.value)}
              />
              <div className="row wrap">
                <Action
                  className=""
                  run={async () => {
                    await api('config', { raw_toml: rawToml, validate_only: true })
                    notify('TOML is valid')
                  }}
                >
                  Validate
                </Action>
                <Action
                  run={async () => {
                    await api('config', { raw_toml: rawToml })
                    await refresh()
                    notify('config.toml saved')
                  }}
                >
                  Save config.toml
                </Action>
              </div>
            </div>
          </details>
        </div>
      </div>
    </>
  )
}
