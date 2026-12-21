import { useState } from 'react'
import { Box, ChevronRight, Monitor, Plus, Settings2, Trash2 } from 'lucide-react'
import { MODEL_TEMPLATES, api, notify, slugify, updateConfig } from '../api'
import { harnessName } from '../components/HarnessPicker'
import {
  Action,
  Dialog,
  Field,
  IconButton,
  Input,
  Logo,
  NumberBox,
  Select,
} from '../components/ui'
import { Topbar, useApp } from '../context/AppContext'
import type { ModelProfile } from '../types'
import { SecretLinkCard } from './EnvironmentPage'

const BLANK_MODEL: ModelProfile = {
  label: '',
  provider: 'gemini',
  model: '',
  base_url: 'https://generativelanguage.googleapis.com',
  api_key_name: 'GEMINI_API_KEY',
  rpm: 0,
  daily: 0,
  timeout_seconds: 30,
  max_input_chars: 12000,
}

export function ModelEditorModal({
  id,
  close,
  onSave,
}: {
  id: string
  close: () => void
  onSave?: (key: string) => void
}) {
  const { state, refresh } = useApp()
  const { models } = state.settings
  const [model, setModel] = useState<ModelProfile>(() =>
    id && models[id] ? { ...models[id] } : { ...MODEL_TEMPLATES.gemini_1 },
  )
  const [templateKey, setTemplateKey] = useState(id ? '' : 'gemini_1')
  const [available, setAvailable] = useState<string[]>([])
  const [tested, setTested] = useState(false)
  const [confirmDelete, setConfirmDelete] = useState(false)

  const patch = (p: Partial<ModelProfile>) => {
    if ('provider' in p || 'base_url' in p || 'api_key_name' in p) setAvailable([])
    setTested(false)
    setModel((prev) => ({ ...prev, ...p }))
  }

  async function save() {
    if (!confirmDelete) {
      if (!model.label.trim()) throw new Error('Name this profile.')
      if (!model.model.trim()) throw new Error('Select or enter a model ID.')
      if (!model.base_url.trim()) throw new Error('Enter the provider base URL.')
    }

    const key = id || slugify(model.label)
    if (!key) throw new Error('Profile name must include letters or numbers.')
    if (
      !confirmDelete &&
      Object.entries(models).some(
        ([k, v]) => k !== key && v.label.toLowerCase() === model.label.trim().toLowerCase(),
      )
    ) {
      throw new Error('Use a unique profile name.')
    }
    if (!confirmDelete && !id && models[key]) {
      throw new Error('A model profile with this name already exists.')
    }

    const next = { ...models, [key]: { ...model, label: model.label.trim() } }
    if (confirmDelete) delete next[key]
    await updateConfig({ models: next })
    await refresh()
    if (!confirmDelete) onSave?.(key)
    close()
    notify(confirmDelete ? 'Model removed' : 'Model saved')
  }

  const isCustomScratch = !id && templateKey === 'custom'

  return (
    <Dialog
      title={id ? 'Edit decision model' : 'Add decision model'}
      close={close}
      wide
      footer={
        <>
          <div className="row">
            {id && (
              <IconButton
                title="Delete model"
                icon={Trash2}
                className={confirmDelete ? 'danger' : ''}
                click={() => setConfirmDelete(!confirmDelete)}
              />
            )}
            {id && (
              <Action
                className=""
                run={async () => {
                  await api('doctor', { profile: id })
                  setTested(true)
                }}
              >
                Test saved model
              </Action>
            )}
          </div>
          <Action className={confirmDelete ? 'danger' : 'primary'} run={save}>
            {confirmDelete ? 'Confirm deletion' : 'Save model'}
          </Action>
        </>
      }
    >
      <div className="stack">
        {!id && (
          <Field
            label="Template"
            hint="Starting points with sensible defaults and rate limits. Customize freely."
          >
            <Select
              value={templateKey}
              onChange={(k) => {
                setTemplateKey(k)
                setModel(k === 'custom' ? { ...BLANK_MODEL } : { ...(MODEL_TEMPLATES[k] || BLANK_MODEL) })
                setAvailable([])
                setTested(false)
              }}
              options={{
                gemini_1: 'Gemini Decisions 1 (5 req/min free-tier default)',
                gemini_2: 'Gemini Decisions 2',
                ollama: 'Local Ollama (OpenAI-compatible)',
                openai_compat: 'OpenAI-compatible API',
                custom: 'Start from scratch',
              }}
            />
          </Field>
        )}

        <Field label="Profile name">
          <Input
            value={model.label}
            placeholder="e.g. Gemini Free Tier"
            onChange={(label) => patch({ label })}
          />
        </Field>

        <div className="stack slim">
          <div className="row between">
            <h4>Model ID</h4>
            <Action
              className="link"
              disabled={!model.base_url || (model.provider === 'gemini' && !model.api_key_name)}
              run={async () => {
                const data = await api<{ models: string[] }>('catalog/provider', model)
                setAvailable(data.models)
                if (!data.models.length) {
                  notify('No models returned by endpoint. Enter a model ID manually.')
                }
              }}
            >
              Load models
            </Action>
          </div>
          {available.length > 0 && (
            <Select
              label="Available models"
              value={available.includes(model.model) ? model.model : ''}
              options={{
                '': 'Select a model',
                ...Object.fromEntries(available.map((name) => [name, name])),
              }}
              onChange={(m) => patch({ model: m })}
            />
          )}
          <Input
            aria-label="Model ID"
            placeholder="e.g. gemini-decision-1 or llama3.2"
            value={model.model}
            onChange={(m) => patch({ model: m })}
          />
        </div>

        {model.api_key_name && <SecretLinkCard name={model.api_key_name} />}

        <hr />
        <h4>Rate limits</h4>
        <p>
          Space requests evenly across all runs using this profile. Set either limit to 0 for no cap.
        </p>
        <div className="row">
          <Field label="Requests / minute">
            <NumberBox value={model.rpm} onChange={(rpm) => patch({ rpm })} />
          </Field>
          <Field label="Requests / day">
            <NumberBox value={model.daily} onChange={(daily) => patch({ daily })} />
          </Field>
        </div>

        <details open={isCustomScratch}>
          <summary>
            <Settings2 />
            Advanced endpoint settings
          </summary>
          <div className="stack">
            <Field label="API format">
              <Select
                options={{ gemini: 'Gemini Decisions API', openai: 'OpenAI-compatible chat' }}
                value={model.provider}
                onChange={(provider) =>
                  patch({
                    provider: provider as ModelProfile['provider'],
                    base_url:
                      provider === 'gemini'
                        ? 'https://generativelanguage.googleapis.com'
                        : 'http://127.0.0.1:11434/v1',
                    api_key_name: provider === 'gemini' ? 'GEMINI_API_KEY' : '',
                  })
                }
              />
            </Field>
            <Field
              label="Base URL"
              hint={
                'Requests go to ' +
                model.base_url +
                (model.provider === 'gemini' ? '/v1beta/decisions' : '/chat/completions')
              }
            >
              <Input value={model.base_url} onChange={(base_url) => patch({ base_url })} />
            </Field>
            <Field
              label="Secret variable name"
              hint={
                model.provider === 'gemini'
                  ? 'Environment variable stored in Environment (e.g. GEMINI_API_KEY).'
                  : 'Leave empty for a local server without authentication.'
              }
            >
              <Input
                value={model.api_key_name}
                placeholder="Optional"
                onChange={(api_key_name) => patch({ api_key_name })}
              />
            </Field>
            <div className="row">
              <Field label="Timeout (seconds)">
                <NumberBox
                  value={model.timeout_seconds}
                  min={1}
                  onChange={(timeout_seconds) => patch({ timeout_seconds })}
                />
              </Field>
              <Field label="Max input characters">
                <NumberBox
                  value={model.max_input_chars}
                  min={100}
                  onChange={(max_input_chars) => patch({ max_input_chars })}
                />
              </Field>
            </div>
          </div>
        </details>

        {tested && <p className="success">The saved model answered a sample test question.</p>}
      </div>
    </Dialog>
  )
}

export function ModelsPage() {
  const { state } = useApp()
  const [editingId, setEditingId] = useState<string>()
  const entries = Object.entries(state.settings.models)

  return (
    <>
      <Topbar title="Models" />
      <div className="page-scroll">
        <div className="page">
          <div>
            <h1>Models</h1>
            <p>Configure reusable decision model profiles with rate limits and inspect installed agent harnesses.</p>
          </div>

          <div className="row between">
            <h3>Decision profiles</h3>
            <button type="button" className="primary" onClick={() => setEditingId('')}>
              <Plus />
              Add model
            </button>
          </div>

          {!entries.length ? (
            <div className="card padded">
              <p>
                No decision models yet. Add Gemini Decisions, a local Ollama model, or any
                OpenAI-compatible endpoint.
              </p>
            </div>
          ) : (
            <div className="card">
              {entries.map(([key, m]) => (
                <button
                  type="button"
                  className="line"
                  key={key}
                  onClick={() => setEditingId(key)}
                >
                  <span className="brand-icon">
                    {m.provider === 'gemini' ? <Logo source="gemini" size={24} /> : <Monitor />}
                  </span>
                  <span className="grow">
                    {m.label}
                    <small>
                      {m.model} · {m.rpm ? `${m.rpm} req/min` : 'No minute limit'}
                      {m.daily ? ` · ${m.daily}/day` : ''}
                    </small>
                  </span>
                  {m.api_key_name && state.secrets[m.api_key_name] === 'missing' && (
                    <span className="badge review">Key missing</span>
                  )}
                  <ChevronRight />
                </button>
              ))}
            </div>
          )}

          <h3>Agent harnesses</h3>
          <div className="card">
            {state.harnesses.map((h) => (
              <div key={h} className="line">
                <Box size={18} />
                <span className="grow">{harnessName(h)}</span>
                <span className={'badge ' + (state.installed[h] ? 'done' : '')}>
                  {state.installed[h] ? 'Installed' : 'Not found'}
                </span>
              </div>
            ))}
          </div>
          <p>
            Select the harness, model, reasoning effort, and working directory inside any Agent
            step. Vigil uses its bundled Conclave library and finds harnesses on your PATH. Run{' '}
            <code>conclave install</code> separately if you want the harness skills and session
            integrations. Vigil messaging works without that setup.
          </p>
        </div>
      </div>

      {editingId !== undefined && (
        <ModelEditorModal id={editingId} close={() => setEditingId(undefined)} />
      )}
    </>
  )
}
