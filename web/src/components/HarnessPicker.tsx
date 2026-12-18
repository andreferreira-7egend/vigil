import { useEffect, useState } from 'react'
import { AlertTriangle, CircleCheck, RefreshCw, Terminal } from 'lucide-react'
import { api, pretty } from '../api'
import { useApp } from '../context/AppContext'
import type { HarnessCatalog, Step } from '../types'
import { Field, IconButton, Input, Select } from './ui'

const HARNESS_NAMES: Record<string, string> = {
  agy: 'Antigravity',
  codex: 'Codex',
  claude: 'Claude Code',
  opencode: 'OpenCode',
}

export const harnessName = (key: string): string => HARNESS_NAMES[key] ?? pretty(key)

function OptionSelect({
  label,
  value,
  options,
  placeholder,
  onChange,
  loading,
}: {
  label: string
  value: string
  options: Record<string, string>
  placeholder: string
  onChange: (value: string) => void
  loading?: boolean
}) {
  const [manual, setManual] = useState(false)
  const [query, setQuery] = useState('')
  const typed = manual || (!!value && !Object.hasOwn(options, value) && !loading)
  const visible = Object.fromEntries(
    Object.entries(options).filter(
      ([id, name]) => id === value || (name + ' ' + id).toLowerCase().includes(query.toLowerCase()),
    ),
  )

  return (
    <div className="stack slim">
      {Object.keys(options).length > 24 && (
        <Input placeholder="Filter models" type="search" value={query} onChange={setQuery} />
      )}
      <Field label={label}>
        <Select
          options={{
            '': loading ? 'Reading catalog…' : 'Harness default',
            ...visible,
            '@custom': 'Enter manually…',
          }}
          value={typed ? '@custom' : value || ''}
          onChange={(v) => {
            setManual(v === '@custom')
            onChange(v === '@custom' ? '' : v)
          }}
        />
      </Field>
      {typed && (
        <Input
          aria-label={'Custom ' + label.toLowerCase()}
          placeholder={placeholder}
          value={value}
          onChange={onChange}
        />
      )}
    </div>
  )
}

export function HarnessPicker({
  step,
  change,
}: {
  step: Step
  change: (patch: Partial<Step>) => void
}) {
  const { state, refresh } = useApp()
  const [catalog, setCatalog] = useState<HarnessCatalog>()
  const [error, setError] = useState('')
  const [refreshSeq, setRefreshSeq] = useState(0)
  const installed = !!state.installed[step.harness]

  const harnessOptions = Object.fromEntries(
    state.harnesses.map((h) => [
      h,
      harnessName(h) + (state.installed[h] ? '' : ' · Not installed'),
    ]),
  )

  useEffect(() => {
    let active = true
    setCatalog(undefined)
    setError('')
    if (installed && step.harness) {
      api<HarnessCatalog>('catalog/harness', {
        harness: step.harness,
        refresh: refreshSeq > 0,
      })
        .then((c) => {
          if (active) setCatalog(c)
        })
        .catch((err) => {
          if (active) setError(err instanceof Error ? err.message : String(err))
        })
    }
    return () => {
      active = false
    }
  }, [step.harness, refreshSeq, installed])

  const modelOptions = Object.fromEntries(
    (catalog?.models || []).map((m) => [
      m.id,
      m.label === m.id ? m.id : `${m.label} · ${m.id}`,
    ]),
  )

  const selectedModel = catalog?.models.find((m) => m.id === step.model)
  const effortBaked = !!selectedModel?.effort_baked
  const efforts = effortBaked
    ? []
    : selectedModel?.efforts?.length
      ? selectedModel.efforts
      : catalog?.efforts || []

  return (
    <>
      <div className="stack slim">
        <div className="row between">
          <h4>Agent harness</h4>
          <IconButton
            title="Refresh harnesses and models"
            icon={RefreshCw}
            click={() => {
              refresh()
                .then(() => setRefreshSeq((n) => n + 1))
                .catch((err) => setError(err instanceof Error ? err.message : String(err)))
            }}
          />
        </div>
        <Select
          label="Agent harness"
          icon={<Terminal size={16} />}
          value={step.harness}
          options={{ '': 'Choose a harness', ...harnessOptions }}
          onChange={(harness) => change({ harness, model: '', effort: '' })}
        />
        {step.harness &&
          (installed ? (
            <small className="row installed">
              <CircleCheck size={14} />
              Installed locally
            </small>
          ) : (
            <div className="warning row">
              <AlertTriangle size={15} />
              <span>
                <b>{harnessName(step.harness)}</b> is not installed on PATH yet. You can still save
                this draft; install <code>{step.harness}</code> before running.
              </span>
            </div>
          ))}
      </div>

      {installed && (
        <>
          <div className="stack slim">
            <OptionSelect
              key={step.harness}
              label="Agent model"
              options={modelOptions}
              loading={!catalog && !error}
              value={step.model}
              placeholder="Model ID"
              onChange={(model) => change({ model, effort: '' })}
            />
            <small>
              {error ||
                catalog?.detail ||
                (catalog
                  ? `${catalog.models.length} models · ${catalog.source}`
                  : 'Checking available models…')}
            </small>
            {catalog?.models.length && step.model && !Object.hasOwn(modelOptions, step.model) ? (
              <small>Custom model ID. Verify that your account supports it before running.</small>
            ) : null}
          </div>

          {effortBaked ? (
            <div className="hint">
              Reasoning effort is already included in <code>{step.model}</code>.
            </div>
          ) : (
            (step.harness !== 'opencode' || step.model) && (
              <OptionSelect
                key={step.harness + ':' + step.model}
                label={step.harness === 'opencode' ? 'Variant' : 'Reasoning effort'}
                options={Object.fromEntries(efforts.map((v) => [v, pretty(v)]))}
                value={step.effort}
                placeholder="Harness-specific value"
                onChange={(effort) => change({ effort })}
              />
            )
          )}
        </>
      )}
    </>
  )
}
