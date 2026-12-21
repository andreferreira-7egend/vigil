import { useEffect, useState } from 'react'
import {
  ArrowLeft,
  ArrowRight,
  ArrowUpRight,
  Check,
  Clock3,
  Pause,
  Play,
  RotateCcw,
  Square,
  SquareActivity,
} from 'lucide-react'
import { api, fail, formatDate, formatDuration, navigate, notify, pairsToObject } from '../api'
import { Transcript } from '../components/Transcript'
import {
  Action,
  Badge,
  Dialog,
  Empty,
  Field,
  KeyValues,
  Logo,
  OutputBlock,
  Select,
  Toggle,
} from '../components/ui'
import { Topbar, useApp } from '../context/AppContext'
import type { Pairs, Run, RunSummary } from '../types'
import { ROUTE_EVENT_STATUSES } from '../workflow/helpers'

const PAGE_SIZE = 50

function useLoad<T>(path: string) {
  const { version } = useApp()
  const [data, setData] = useState<{ path: string; value: T }>()
  useEffect(() => {
    let active = true
    api<T>(path)
      .then((value) => {
        if (active) setData({ path, value })
      })
      .catch(fail)
    return () => {
      active = false
    }
  }, [path, version])
  return data?.path === path ? data.value : null
}

function WaitCountdown({ resumeAt }: { resumeAt: string }) {
  const [remaining, setRemaining] = useState(() =>
    Math.max(0, Math.ceil((new Date(resumeAt).getTime() - Date.now()) / 1000)),
  )

  useEffect(() => {
    const tick = () => {
      setRemaining(Math.max(0, Math.ceil((new Date(resumeAt).getTime() - Date.now()) / 1000)))
    }
    tick()
    const id = window.setInterval(tick, 1000)
    return () => clearInterval(id)
  }, [resumeAt])

  return (
    <div className="hint row">
      <Clock3 size={15} />
      <span>
        {remaining > 0
          ? `Waiting — resumes automatically in ${formatDuration(remaining)}`
          : 'Wait timer elapsed — resuming…'}
      </span>
    </div>
  )
}

function RunDetailView({ run }: { run: Run }) {
  const { refresh, progress } = useApp()
  const [selectedIdx, setSelectedIdx] = useState<number>()
  const [jumpIdx, setJumpIdx] = useState<number>()
  const [resumeSession, setResumeSession] = useState(true)
  const [note, setNote] = useState('')
  const [confirmExit, setConfirmExit] = useState(false)
  const [endStatus, setEndStatus] = useState('')
  const [editingVars, setEditingVars] = useState<Pairs>()

  const step = run.steps[selectedIdx ?? run.current_step]
  const current = run.steps[run.current_step]
  const isActive = run.status === 'running'
  const isPaused = run.status === 'waiting_review'
  const stepProgress = step ? progress[`${run.id}:${step.step_index}`] : undefined
  const stepVarEntries = step
    ? Object.entries(step.vars).filter(
        ([k, v]) => !(step.runner === 'shell' && k === 'stdout' && v === step.output_text),
      )
    : []

  async function sendCommand(action: string, payload: object) {
    await api(`runs/${run.id}/${action}`, payload)
    setNote('')
    setJumpIdx(undefined)
    setConfirmExit(false)
    setEditingVars(undefined)
    setSelectedIdx(undefined)
    await refresh()
  }

  return (
    <div className="stack">
      <div className="row wrap">
        <h2>
          #{run.id} · {run.workflow_label}
        </h2>
        <Badge status={run.status} />
      </div>

      <div className="row wrap">
        <button type="button" className="link" onClick={() => navigate('inbox/' + run.event_id)}>
          Inbox item #{run.event_id}
          <ArrowUpRight />
        </button>
        <button
          type="button"
          className="link"
          onClick={() => navigate('workflows/' + run.workflow_slug)}
        >
          Workflow
          <ArrowUpRight />
        </button>
        <small>
          {run.total_turns} / {run.max_turns} turns
        </small>
      </div>

      {run.error && <p className="alert">{run.error}</p>}

      <div className="run-steps">
        {run.steps.map((s, i) => (
          <button
            type="button"
            key={s.step_id || i}
            className={s === step ? 'selected' : ''}
            onClick={() => setSelectedIdx(i)}
          >
            <i className={'dot ' + s.status} />
            {i + 1}. {s.name}
            {s.settings.background && <small>{s.status}</small>}
          </button>
        ))}
      </div>

      {step && (
        <>
          <div className="row between">
            <h3>{step.name}</h3>
            <Badge status={step.status} />
          </div>

          {step.settings.join && (
            <small>
              {step.status === 'running' ? 'Waiting for' : 'Wait for'}{' '}
              {step.settings.join.includes('*')
                ? 'all outstanding steps'
                : run.steps
                    .filter((s) => step.settings.join?.includes(s.step_id))
                    .map((s) => s.name)
                    .join(', ')}
            </small>
          )}
          {step.runner === 'send' && (
            <small>
              {step.vars.message_id ? 'Delivered to' : 'Destination'} {step.settings.host} ·{' '}
              {step.settings.port}
            </small>
          )}
          {step.runner === 'shell' && (
            <small>
              {step.settings.shell}
              {step.vars.exit_code && ` · Exit ${step.vars.exit_code}`}
              {step.settings.timeout_seconds &&
                ` · ${formatDuration(step.settings.timeout_seconds)} timeout`}
            </small>
          )}

          {step.runner === 'wait' && step.status === 'running' && step.resume_at && (
            <WaitCountdown resumeAt={step.resume_at} />
          )}

          {step.runner === 'agent' && step.status !== 'pending' && (
            <Transcript key={`${run.id}:${step.step_index}`} runId={run.id} step={step} />
          )}

          {step.runner !== 'agent' && isActive && stepProgress?.preview && (
            <p>{stepProgress.preview}</p>
          )}

          {step.route_note && <div className="hint">{step.route_note}</div>}
          {step.error && step.error !== run.error && <div className="alert">{step.error}</div>}
          {step.output_text && <OutputBlock text={step.output_text} />}

          <details open={stepVarEntries.length > 0 || (!!step.error && isPaused)}>
            <summary>Step values</summary>
            <div className="stack slim">
              {stepVarEntries.map(([k, v]) => (
                <div className="kv" key={k}>
                  <code>{k}</code>
                  <span>{v}</span>
                </div>
              ))}
              {!stepVarEntries.length && <small>No variables recorded on this step.</small>}
              {step.result_file && <small>Result file · {step.result_file}</small>}
              {!isActive && (
                <button
                  type="button"
                  onClick={() =>
                    setEditingVars(
                      Object.entries({
                        ...Object.fromEntries(Object.keys(step.outputs).map((k) => [k, ''])),
                        ...step.vars,
                      }),
                    )
                  }
                >
                  Edit values
                </button>
              )}
            </div>
          </details>

          {step.rendered_prompt && (step.runner !== 'send' || !step.output_text) && (
            <details>
              <summary>
                {step.runner === 'shell'
                  ? 'Command'
                  : step.runner === 'send'
                    ? 'Message'
                    : 'Rendered input'}
              </summary>
              <pre>{step.rendered_prompt}</pre>
            </details>
          )}
        </>
      )}

      {!!run.route_log.length && (
        <details>
          <summary>Route history</summary>
          <div className="stack tight">
            {run.route_log.map((r, i) => (
              <small key={i}>
                Turn {r.turn} · {r.step_name} · {r.when} → {r.action} {r.target}
              </small>
            ))}
          </div>
        </details>
      )}

      {run.final_output && run.final_output !== step?.output_text && (
        <div className="stack slim">
          <h4>Final output</h4>
          <OutputBlock text={run.final_output} />
        </div>
      )}

      {isPaused && current && (
        <Field
          label="Review note"
          hint={
            current.routes.length
              ? 'Routes will evaluate this note and your confirmed step values.'
              : undefined
          }
        >
          <textarea
            rows={2}
            placeholder="Optional instructions for the next turn"
            value={note}
            onChange={(e) => setNote(e.target.value)}
          />
        </Field>
      )}

      <div className="row wrap">
        {isActive && current && (
          <Action disabled={current.pause_after} run={() => sendCommand('pause', {})}>
            <Pause />
            {current.pause_after ? 'Pause requested' : 'Pause after step'}
          </Action>
        )}
        {isPaused && current && (
          <Action run={() => sendCommand('continue', { steering: note })}>
            <Play />
            {run.current_step === run.steps.length - 1 && !current.routes.length
              ? 'Finish review'
              : 'Continue'}
          </Action>
        )}
        {step && (
          <button type="button" onClick={() => setJumpIdx(step.step_index)}>
            <RotateCcw />
            Go to step
          </button>
        )}
        {(isActive || isPaused) && (
          <button type="button" className="danger" onClick={() => setConfirmExit(true)}>
            <Square />
            Stop
          </button>
        )}
        {!isActive && !isPaused && (
          <Action
            className=""
            run={async () => {
              await api(`events/${run.event_id}/status`, { status: 'done' })
              await refresh()
              notify('Item marked done')
            }}
          >
            <Check />
            Mark item done
          </Action>
        )}
      </div>

      {jumpIdx !== undefined && (
        <Dialog
          title="Go to step"
          close={() => setJumpIdx(undefined)}
          footer={
            <>
              <button type="button" onClick={() => setJumpIdx(undefined)}>
                Cancel
              </button>
              <Action
                run={() =>
                  sendCommand('goto', {
                    step_index: jumpIdx,
                    feedback: note,
                    resume_session: resumeSession,
                  })
                }
              >
                Run from here
              </Action>
            </>
          }
        >
          <div className="stack">
            <Field label="Target step">
              <Select
                options={Object.fromEntries(
                  run.steps.map((s, i) => ['s' + i, `${i + 1}. ${s.name}`]),
                )}
                value={'s' + jumpIdx}
                onChange={(s) => setJumpIdx(Number(s.slice(1)))}
              />
            </Field>
            <Field label="Feedback">
              <textarea rows={3} value={note} onChange={(e) => setNote(e.target.value)} />
            </Field>
            {run.steps[jumpIdx]?.runner === 'agent' && (
              <Toggle
                label="Resume existing agent session"
                checked={resumeSession}
                change={setResumeSession}
              />
            )}
            <p>Stops any active turn and clears outputs from this step onward.</p>
          </div>
        </Dialog>
      )}

      {confirmExit && (
        <Dialog
          title="Stop this run?"
          close={() => setConfirmExit(false)}
          footer={
            <>
              <Action
                className=""
                run={() => sendCommand('exit', { keep_output: false, event_status: endStatus })}
              >
                Cancel & discard
              </Action>
              <Action
                className="danger"
                run={() => sendCommand('exit', { keep_output: true, event_status: endStatus })}
              >
                Stop & keep output
              </Action>
            </>
          }
        >
          <div className="stack">
            <Field label="Set inbox status">
              <Select options={ROUTE_EVENT_STATUSES} value={endStatus} onChange={setEndStatus} />
            </Field>
          </div>
        </Dialog>
      )}

      {editingVars && step && (
        <Dialog
          title="Edit step values"
          close={() => setEditingVars(undefined)}
          footer={
            <>
              <button type="button" onClick={() => setEditingVars(undefined)}>
                Cancel
              </button>
              <Action
                run={() =>
                  sendCommand('vars', {
                    step_index: step.step_index,
                    variables: pairsToObject(editingVars),
                  })
                }
              >
                Save values
              </Action>
            </>
          }
        >
          <div className="stack">
            {Object.keys(step.outputs).length ? (
              editingVars.map(([k, v], i) => {
                const o = step.outputs[k]
                const setValue = (value: string) =>
                  setEditingVars(
                    editingVars.map(([key, prev], j) => [key, i === j ? value : prev]),
                  )
                return (
                  <Field
                    key={k}
                    label={k + (o?.required ? ' · Required' : '')}
                    hint={o?.description}
                  >
                    {o?.type === 'enum' ? (
                      <Select
                        value={v}
                        options={{
                          '': o.default || 'Choose a value',
                          ...Object.fromEntries(o.values.map((val) => [val, val])),
                        }}
                        onChange={setValue}
                      />
                    ) : (
                      <textarea rows={3} value={v} onChange={(e) => setValue(e.target.value)} />
                    )}
                  </Field>
                )
              })
            ) : (
              <KeyValues rows={editingVars} change={setEditingVars} />
            )}
          </div>
        </Dialog>
      )}
    </div>
  )
}

function RunDetailLoader({ id }: { id: string }) {
  const data = useLoad<{ run: Run }>('runs/' + id)
  return data ? <RunDetailView run={data.run} /> : <span className="loader" />
}

export function RunsPage({ id }: { id: string }) {
  const [filter, setFilter] = useState('all')
  const basePath = 'runs?status=' + encodeURIComponent(filter)
  const [cursor, setCursor] = useState({ path: basePath, offset: 0 })
  const offset = cursor.path === basePath ? cursor.offset : 0
  const data = useLoad<{ runs: RunSummary[] }>(
    `${basePath}&compact=1&limit=${PAGE_SIZE + 1}&offset=${offset}`,
  )

  return (
    <>
      <Topbar
        title="Runs"
        tools={
          <Select
            label="Run status"
            value={filter}
            onChange={setFilter}
            options={{
              all: 'All runs',
              active: 'Active',
              running: 'Running',
              waiting_review: 'Waiting for review',
              failed: 'Failed',
              'completed,exited_early': 'Finished',
              cancelled: 'Cancelled',
            }}
          />
        }
      />

      <div className={'master ' + (id ? 'open-detail' : '')}>
        <section className="collection">
          <div className="entries" key={offset}>
            {data?.runs.slice(0, PAGE_SIZE).map((r) => (
              <button
                type="button"
                className={'entry ' + (String(r.id) === id ? 'active' : '')}
                key={r.id}
                onClick={() => navigate('runs/' + r.id)}
              >
                <Logo source={r.event_source || ''} />
                <span className="cut">
                  #{r.id} · {r.workflow_label}
                  <small>{r.event_title}</small>
                  <small>{formatDate(r.created_at)}</small>
                </span>
                <Badge status={r.status} />
              </button>
            ))}

            {data && !data.runs.length && (
              <Empty
                icon={SquareActivity}
                title={filter === 'all' ? 'No runs yet' : 'No matching runs'}
              >
                <p>Open an inbox item or attach a source trigger to run a workflow.</p>
                <button type="button" onClick={() => navigate('inbox')}>
                  Open inbox <ArrowRight />
                </button>
              </Empty>
            )}
          </div>

          {data && (offset > 0 || data.runs.length > PAGE_SIZE) && (
            <div className="row pagination">
              <button
                type="button"
                disabled={!offset}
                onClick={() => setCursor({ path: basePath, offset: Math.max(0, offset - PAGE_SIZE) })}
              >
                <ArrowLeft />
                Previous
              </button>
              <small>Page {1 + offset / PAGE_SIZE}</small>
              <button
                type="button"
                disabled={data.runs.length <= PAGE_SIZE}
                onClick={() => setCursor({ path: basePath, offset: offset + PAGE_SIZE })}
              >
                Next
                <ArrowRight />
              </button>
            </div>
          )}
        </section>

        {id && (
          <section className="detail">
            <button type="button" className="link" onClick={() => navigate('runs')}>
              <ArrowLeft />
              All runs
            </button>
            <RunDetailLoader key={id} id={id} />
          </section>
        )}
      </div>
    </>
  )
}
