import { useState } from 'react'
import { KeyRound, LockKeyhole, Plus, Trash2 } from 'lucide-react'
import { api, notify } from '../api'
import { Action, Dialog, Empty, Field, IconButton, Input } from '../components/ui'
import { Topbar, useApp } from '../context/AppContext'

export function SecretEditorModal({
  initial,
  close,
  onSave,
}: {
  initial: string
  close: () => void
  onSave?: (name: string) => void
}) {
  const { state, refresh } = useApp()
  const [name, setName] = useState(initial)
  const [value, setValue] = useState('')

  async function save() {
    const trimmed = name.trim()
    await api('secrets', { name: trimmed, value })
    setValue('')
    await refresh()
    onSave?.(trimmed)
    close()
    notify('Secret saved')
  }

  return (
    <Dialog
      title={state.secrets[initial] === 'saved' ? 'Replace secret' : 'Add secret'}
      close={close}
      footer={
        <>
          <span />
          <Action run={save} disabled={!name.trim() || !value.trim()}>
            <LockKeyhole />
            Save secret
          </Action>
        </>
      }
    >
      <div className="stack">
        <Field label="Variable name">
          <Input
            value={name}
            onChange={setName}
            placeholder="GEMINI_API_KEY"
            disabled={!!initial}
          />
        </Field>
        <Field label="Secret value">
          <Input
            value={value}
            type="password"
            autoComplete="new-password"
            onChange={setValue}
            placeholder="Paste your key or token"
          />
        </Field>
        <div className="hint">
          Stored locally in a private file with owner-only permissions (0600).
          <small>{state.env_path}</small>
        </div>
      </div>
    </Dialog>
  )
}

export function SecretLinkCard({ name, hint }: { name: string; hint?: string }) {
  const { state } = useApp()
  const [editing, setEditing] = useState(false)
  if (!name) return null
  const isSaved = state.secrets[name] === 'saved'
  return (
    <div className="secret-link row between">
      <span className="cut">
        <b>{name}</b>
        <small>{isSaved ? 'Saved locally' : hint || 'Not set'}</small>
      </span>
      <button type="button" onClick={() => setEditing(true)}>
        {isSaved ? 'Replace' : 'Set value'}
      </button>
      {editing && <SecretEditorModal initial={name} close={() => setEditing(false)} />}
    </div>
  )
}

export function EnvironmentPage() {
  const { state, refresh } = useApp()
  const [editingKey, setEditingKey] = useState<string>()
  const [deletingKey, setDeletingKey] = useState('')

  const entries = Object.entries(state.secrets)

  return (
    <>
      <Topbar title="Environment" />
      <div className="page-scroll">
        <div className="page">
          <div>
            <h1>Environment</h1>
            <p>
              Manage API keys and access tokens for this workspace. Saved values are never displayed
              after saving.
            </p>
          </div>

          <div className="row between">
            <h3>Secrets</h3>
            <button type="button" className="primary" onClick={() => setEditingKey('')}>
              <Plus />
              Add secret
            </button>
          </div>

          {!entries.length ? (
            <Empty icon={LockKeyhole} title="No secrets yet">
              <p>Add a secret here or inline while configuring a source or model.</p>
            </Empty>
          ) : (
            <section className="card">
              {entries.map(([key, status]) => (
                <div className="line" key={key}>
                  <KeyRound size={17} />
                  <div className="grow cut">
                    {key}
                    <small>{status === 'saved' ? 'Saved locally' : 'Not set'}</small>
                  </div>
                  <span className={'badge ' + (status === 'saved' ? 'done' : 'warning-pill')}>
                    {status === 'saved' ? 'Saved' : 'Missing'}
                  </span>
                  <button type="button" onClick={() => setEditingKey(key)}>
                    {status === 'saved' ? 'Replace' : 'Set value'}
                  </button>
                  {status === 'saved' && (
                    <IconButton
                      title={'Remove ' + key}
                      icon={Trash2}
                      click={() => setDeletingKey(key)}
                    />
                  )}
                </div>
              ))}
            </section>
          )}

          <p>
            All secrets are read exclusively from <code>{state.env_path}</code>. Host shell
            environment variables are never read implicitly.
          </p>
        </div>
      </div>

      {editingKey !== undefined && (
        <SecretEditorModal initial={editingKey} close={() => setEditingKey(undefined)} />
      )}

      {deletingKey && (
        <Dialog
          title={`Remove ${deletingKey}?`}
          close={() => setDeletingKey('')}
          footer={
            <>
              <button type="button" onClick={() => setDeletingKey('')}>
                Cancel
              </button>
              <Action
                className="danger"
                run={async () => {
                  await api('secrets', { name: deletingKey, remove: true })
                  await refresh()
                  setDeletingKey('')
                  notify('Secret removed')
                }}
              >
                Remove secret
              </Action>
            </>
          }
        >
          <p>Sources or decision models referencing {deletingKey} will stop working until replaced.</p>
        </Dialog>
      )}
    </>
  )
}
