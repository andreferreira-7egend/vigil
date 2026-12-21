import { useEffect, useState } from 'react'
import { ArrowUpRight, ChevronRight, Clock3, Settings2 } from 'lucide-react'
import { api, fail, formatDate, notify, updateConfig } from '../api'
import {
  Action,
  Dialog,
  Field,
  Input,
  Logo,
  MultiSelect,
  NumberBox,
  Select,
  TagInput,
  Tile,
  Toggle,
} from '../components/ui'
import { Topbar, useApp } from '../context/AppContext'
import type { SourceSchema, SourceSettingDef } from '../types'
import { SecretLinkCard } from './EnvironmentPage'

function SlackOAuthControl({ authenticated }: { authenticated: boolean }) {
  const { refresh } = useApp()
  const [login, setLogin] = useState<Record<string, string>>({})
  const active = login.status === 'waiting' || login.status === 'starting'

  useEffect(() => {
    if (!active) return
    const timer = window.setInterval(() => {
      api<Record<string, string>>('slack/login')
        .then((res) => {
          setLogin(res)
          if (res.status === 'connected') refresh()
        })
        .catch(fail)
    }, 1200)
    return () => clearInterval(timer)
  }, [active, refresh])

  return (
    <div className="stack slim">
      <p>
        {authenticated
          ? 'OAuth token saved.'
          : 'Connect once to authorize read access to your Slack messages.'}{' '}
        Save OAuth changes first if you customized the client ID or port.
      </p>
      <div className="row wrap">
        <Action
          disabled={active}
          className=""
          run={async () => setLogin(await api('slack/login', {}))}
        >
          <Logo source="slack" />
          {authenticated ? 'Reconnect Slack' : 'Connect Slack'}
        </Action>
        {active &&
          (login.url && login.url.startsWith('https://') ? (
            <a href={login.url} target="_blank" rel="noreferrer" className="button primary">
              Authorize in Slack <ArrowUpRight />
            </a>
          ) : (
            <small>Starting Slack authorization…</small>
          ))}
      </div>
      {login.status === 'connected' && <p className="success">Slack connected</p>}
      {login.error && <p className="alert">{login.error}</p>}
    </div>
  )
}

function SettingField({
  def,
  value,
  onChange,
  secretOverride,
}: {
  def: SourceSettingDef
  value: any
  onChange: (next: any) => void
  secretOverride?: string
}) {
  if (def.kind === 'toggle') {
    return (
      <div className="stack tight">
        <Toggle label={def.label} checked={Boolean(value)} change={onChange} />
        {def.description && <small>{def.description}</small>}
      </div>
    )
  }

  if (def.kind === 'secret') {
    return <SecretLinkCard name={secretOverride || def.secret_name || def.key} hint={def.description} />
  }

  if (def.kind === 'multiselect') {
    const arr = Array.isArray(value) ? value.map(String) : []
    return (
      <Field label={def.label} hint={def.description}>
        <MultiSelect options={def.options} value={arr} onChange={onChange} />
      </Field>
    )
  }

  if (def.kind === 'tags') {
    const arr = Array.isArray(value) ? value.map(String) : []
    return (
      <Field label={def.label} hint={def.description}>
        <TagInput value={arr} placeholder={def.placeholder} onChange={onChange} />
      </Field>
    )
  }

  if (def.kind === 'select') {
    const opts = Object.fromEntries(def.options.map((o) => [o.value, o.label]))
    return (
      <Field label={def.label} hint={def.description}>
        <Select options={opts} value={String(value ?? '')} onChange={onChange} />
      </Field>
    )
  }

  if (def.kind === 'number') {
    return (
      <Field label={def.label} hint={def.description}>
        <NumberBox
          value={Number(value ?? def.min ?? 0)}
          min={def.min ?? 0}
          max={def.max ?? undefined}
          onChange={onChange}
        />
      </Field>
    )
  }

  return (
    <Field label={def.label} hint={def.description}>
      <Input value={String(value ?? '')} placeholder={def.placeholder} onChange={onChange} />
    </Field>
  )
}

function SourceEditorModal({ schema, close }: { schema: SourceSchema; close: () => void }) {
  const { state, refresh } = useApp()
  const { server, sources } = state.settings
  const initialConfig = sources[schema.name] || {}
  const [config, setConfig] = useState<Record<string, any>>({ ...initialConfig })
  const [trigger, setTrigger] = useState(server.triggers[schema.name] || '')
  const [check, setCheck] = useState<{ ok: boolean; detail: string }>()

  const secretKeys = new Set(schema.settings.filter((d) => d.kind === 'secret').map((d) => d.key))
  const draftPayload = Object.fromEntries(
    Object.entries(config)
      .filter(
        ([k, v]) =>
          k !== 'authenticated' && !secretKeys.has(k) && v !== null && v !== undefined,
      )
      .map(([k, v]) => [
        k,
        Array.isArray(v) ? v.map((s) => String(s).trim()).filter(Boolean) : v,
      ]),
  )

  function setField(key: string, value: unknown) {
    setConfig((prev) => ({ ...prev, [key]: value }))
    setCheck(undefined)
  }

  function isVisible(def: SourceSettingDef): boolean {
    if (!def.show_when) return true
    return Object.entries(def.show_when).every(([k, expected]) => String(config[k] ?? '') === expected)
  }

  const visibleSettings = schema.settings.filter((d) => d.key !== 'enabled' && isVisible(d))
  const mainSettings = visibleSettings.filter((d) => !d.advanced)
  const advancedSettings = visibleSettings.filter((d) => d.advanced)

  const dynamicAdoSecret =
    schema.name === 'ado' && Array.isArray(config.token_env_vars) && config.token_env_vars[0]
      ? String(config.token_env_vars[0])
      : undefined
  const hasSecretField = mainSettings.some((d) => d.kind === 'secret')

  async function save() {
    const triggers = { ...server.triggers, [schema.name]: trigger }
    await updateConfig({ [schema.name]: draftPayload, 'server.triggers': triggers })
    await refresh()
    notify(`${schema.label} saved`)
    close()
  }

  return (
    <Dialog
      title={schema.label}
      close={close}
      wide
      footer={
        <>
          <Action
            className=""
            run={async () =>
              setCheck(await api('doctor', { source: schema.name, draft: draftPayload }))
            }
          >
            {schema.push ? 'Check settings' : 'Test connection'}
          </Action>
          <Action run={save}>Save source</Action>
        </>
      }
    >
      <div className="stack">
        <p>{schema.description}</p>
        {state.source_errors[schema.name] && (
          <p className="alert">{state.source_errors[schema.name]}</p>
        )}
        <div className="stack tight">
          <Toggle
            label="Enable source"
            checked={Boolean(config.enabled)}
            change={(v) => setField('enabled', v)}
          />
          <small>
            {schema.push
              ? 'Start listening as soon as you save this source.'
              : 'Watch this source for new items and include it in inbox checks.'}
          </small>
        </div>

        <Field
          label="When a new item arrives"
          hint={
            trigger
              ? 'New items start this workflow automatically. Actions can run commands, edit files and send messages without asking.'
              : 'Items arrive as Pending in your Inbox until you run a workflow manually.'
          }
        >
          <Select
            options={{
              '': 'Manual only (keep in Inbox)',
              ...Object.fromEntries(state.workflows.map((w) => [w.slug, `Run · ${w.label}`])),
            }}
            value={trigger}
            onChange={setTrigger}
          />
        </Field>

        {schema.auth_flow.kind === 'slack_oauth' && config.backend !== 'claude-mock' && (
          <>
            <hr />
            <h4>Authentication</h4>
            <SlackOAuthControl authenticated={Boolean(initialConfig.authenticated)} />
          </>
        )}

        {schema.auth_flow.kind === 'secret' && !hasSecretField && schema.auth_flow.secret_name && (
          <>
            <hr />
            <h4>Authentication</h4>
            <SecretLinkCard name={dynamicAdoSecret || schema.auth_flow.secret_name} />
          </>
        )}

        {mainSettings.length > 0 && (
          <div className="stack">
            <hr />
            <h4>Configuration</h4>
            {mainSettings.map((def) => (
              <SettingField
                key={def.key}
                def={def}
                value={config[def.key]}
                secretOverride={def.kind === 'secret' ? dynamicAdoSecret : undefined}
                onChange={(v) => setField(def.key, v)}
              />
            ))}
          </div>
        )}

        {advancedSettings.length > 0 && (
          <details>
            <summary>
              <Settings2 />
              Advanced settings
            </summary>
            <div className="stack">
              {advancedSettings.map((def) => (
                <SettingField
                  key={def.key}
                  def={def}
                  value={config[def.key]}
                  secretOverride={def.kind === 'secret' ? dynamicAdoSecret : undefined}
                  onChange={(v) => setField(def.key, v)}
                />
              ))}
            </div>
          </details>
        )}

        {check && <p className={check.ok ? 'success' : 'alert'}>{check.detail}</p>}
      </div>
    </Dialog>
  )
}

export function SourcesPage() {
  const { state, refresh } = useApp()
  const [editing, setEditing] = useState<SourceSchema>()
  const { poller, settings } = state
  const anyEnabled = state.source_schemas.some(
    (s) => !s.push && Boolean(settings.sources[s.name]?.enabled),
  )

  return (
    <>
      <Topbar title="Sources" />
      <div className="page-scroll">
        <div className="page">
          <div>
            <h1>Sources</h1>
            <p>Connect the channels where people reach you and choose which workflow runs on arrival.</p>
          </div>

          <div className="card">
            {state.source_schemas.map((schema) => {
              const cfg = settings.sources[schema.name] || {}
              const triggerSlug = settings.server.triggers[schema.name]
              const triggerLabel = triggerSlug
                ? state.workflows.find((w) => w.slug === triggerSlug)?.label || triggerSlug
                : 'Manual'
              const status = poller.last_summary.sources?.[schema.name]
              const error = status?.error || state.source_errors[schema.name]
              return (
                <button
                  type="button"
                  className="line"
                  key={schema.name}
                  onClick={() => setEditing(schema)}
                >
                  <span className="brand-icon">
                    <Logo source={schema.name} size={23} />
                  </span>
                  <span className="grow">
                    {schema.label}
                    <small>
                      {triggerLabel}
                      {schema.push && cfg.enabled && !error ? ' · Listening' : ''}
                      {status && !status.error ? ` · ${status.inserted} new` : ''}
                    </small>
                  </span>
                  <span className={'badge ' + (error ? 'failed' : cfg.enabled ? 'done' : '')}>
                    {error ? 'Check connection' : cfg.enabled ? 'Enabled' : 'Disabled'}
                  </span>
                  <ChevronRight />
                </button>
              )
            })}
          </div>

          <div className="card">
            <div className="line">
              <Tile icon={Clock3} />
              <div className="grow">
                Polling {poller.auto_enabled ? `every ${poller.interval_seconds}s` : 'paused'}
                <small>Last poll · {formatDate(poller.last_poll_at)}</small>
              </div>
              <Action
                className=""
                disabled={!anyEnabled || poller.is_polling}
                run={async () => {
                  await api('poll', {})
                  notify('Checking enabled sources')
                }}
              >
                Poll now
              </Action>
              <Action
                disabled={!anyEnabled && !poller.auto_enabled}
                run={async () => {
                  await api('poller/toggle', { enabled: !poller.auto_enabled })
                  await refresh()
                }}
              >
                {poller.auto_enabled ? 'Pause' : 'Start polling'}
              </Action>
            </div>
          </div>

          {poller.last_error && <p className="alert">{poller.last_error}</p>}
          {Object.entries(poller.last_summary.sources || {}).map(
            ([k, v]) =>
              v.error && (
                <p className="alert" key={k}>
                  {k} · {v.error}
                </p>
              ),
          )}
        </div>
      </div>

      {editing && <SourceEditorModal schema={editing} close={() => setEditing(undefined)} />}
    </>
  )
}
