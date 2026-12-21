import { useEffect, useRef, useState } from 'react'
import { FlaskConical, Route as RouteIcon } from 'lucide-react'
import { api, encodeWorkflow, fail, pretty } from '../api'
import { Action, Badge, Field, Input, Select } from '../components/ui'
import { useApp } from '../context/AppContext'
import type { ItemSummary, PreviewResult, SourceSchema, Step, Workflow } from '../types'
import {
  ROUTE_ACTIONS,
  STEP_TYPES,
  branchFields,
  conditionFieldName,
  triggerSources,
  workflowVariables,
} from './helpers'

function samplePayload(schema: SourceSchema, message: string, overrides: Record<string, string>) {
  const payload = structuredClone(schema.sample_event.payload || {})
  const primary = schema.default_message_template.match(/event\.payload\.([\w.]+)/)?.[1]
  for (const field of schema.fields) {
    const path = field.template.match(/event\.payload\.([\w.]+)/)?.[1]
    if (!path) continue
    const value = overrides[field.key] || (path === primary ? message : '')
    if (!value) continue
    const keys = path.split('.')
    let parent = payload
    for (const key of keys.slice(0, -1)) {
      const child = parent[key]
      if (!child || typeof child !== 'object') parent[key] = {}
      parent = parent[key] as Record<string, unknown>
    }
    parent[keys[keys.length - 1]] = value
  }
  return payload
}

function RenderedAction({
  step,
  text,
  inputs,
}: {
  step: Step
  text: string
  inputs?: Record<string, string>
}) {
  if (step.runner !== 'send' && step.runner !== 'shell') return null
  return (
    <>
      <small>
        {step.runner === 'shell'
          ? `${step.shell.shell} · ${step.shell.timeout_seconds}s timeout`
          : `To ${step.send.host} · ${step.send.port}`}
      </small>
      <pre>{text || '(empty)'}</pre>
      {inputs?.stdin && (
        <>
          <small>Standard input</small>
          <pre>{inputs.stdin}</pre>
        </>
      )}
      {inputs?.thread && <small>Thread · {inputs.thread}</small>}
    </>
  )
}

export function PreviewTab({ flow, index }: { flow: Workflow; index: number }) {
  const { state } = useApp()
  const schemas = state.source_schemas
  const [mode, setMode] = useState<'workflow' | 'step'>('workflow')
  const [items, setItems] = useState<ItemSummary[]>([])
  const [eventId, setEventId] = useState('')
  const [source, setSource] = useState(triggerSources(flow, state)[0] || schemas[0]?.name || '')
  const activeSchema = schemas.find((s) => s.name === source) ?? schemas[0]

  const [title, setTitle] = useState('')
  const [author, setAuthor] = useState('')
  const [eventType, setEventType] = useState('')
  const [payloadOverrides, setPayloadOverrides] = useState<Record<string, string>>({})
  const [values, setValues] = useState<Record<string, string>>({})
  const [prevOutput, setPrevOutput] = useState('')
  const [sampleOutputs, setSampleOutputs] = useState<Record<string, string>>({})
  const [steering, setSteering] = useState('')
  const [result, setResult] = useState<PreviewResult>()
  const resultRef = useRef<HTMLDivElement>(null)

  const step = flow.steps[index]
  const previous = flow.steps
    .slice(0, index)
    .reverse()
    .find((s) => !s.background)
  const isReviewGate = step.pause_after || (step.runner === 'wait' && !step.seconds && !step.join)
  const toSimulate =
    mode === 'workflow'
      ? flow.steps
      : flow.steps.slice(0, step.runner === 'condition' ? index : index + 1)
  const vars = {
    ...workflowVariables(toSimulate.filter((s) => !s.join)),
    ...branchFields(toSimulate, true),
  }
  for (const key of Object.keys(vars)) {
    if (key === 'stdout' || key.endsWith('.vars.stdout')) delete vars[key]
  }

  useEffect(() => {
    api<{ items: ItemSummary[] }>('events?bucket=all&compact=1&limit=100')
      .then((r) => setItems(r.items))
      .catch(fail)
  }, [])

  useEffect(() => {
    if (result) resultRef.current?.scrollIntoView({ block: 'start', behavior: 'smooth' })
  }, [result])

  async function runPreview() {
    const sample_vars = Object.fromEntries(
      Object.entries(vars).map(([k, opts]) => [k, values[k] ?? opts[0] ?? '']),
    )
    const baseSample = activeSchema?.sample_event
    const res = await api<PreviewResult>('workflows/preview', {
      ...encodeWorkflow(flow),
      mode,
      step_index: index,
      event_id: eventId || undefined,
      sample_vars,
      steering,
      reviewed: isReviewGate && !!step.routes.length,
      sample_outputs:
        mode === 'step' && previous && prevOutput
          ? { ...sampleOutputs, [previous.id]: prevOutput }
          : sampleOutputs,
      sample_event: {
        source,
        title: title || baseSample?.title || 'Sample incoming item',
        author: author || baseSample?.author || 'alice',
        event_type: eventType || baseSample?.event_type || 'message',
        url: baseSample?.url || '',
        payload: samplePayload(activeSchema, title, payloadOverrides),
      },
    })
    setResult(res)
  }

  return (
    <div className="stack">
      <div className="segmented" role="tablist" aria-label="Preview mode">
        <button
          type="button"
          role="tab"
          aria-selected={mode === 'workflow'}
          className={mode === 'workflow' ? 'active' : ''}
          onClick={() => {
            setMode('workflow')
            setResult(undefined)
          }}
        >
          Trace workflow
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={mode === 'step'}
          className={mode === 'step' ? 'active' : ''}
          onClick={() => {
            setMode('step')
            setResult(undefined)
          }}
        >
          Test this step
        </button>
      </div>

      <p>
        {mode === 'workflow'
          ? 'Trace the workflow with sample data. Vigil skips commands, deliveries, model calls and inbox changes.'
          : 'Inspect this step’s input and route without running any actions.'}
      </p>

      <Field label="Test input">
        <Select
          options={{
            '': 'Sample message',
            ...Object.fromEntries(items.map((e) => ['i' + e.id, e.title])),
          }}
          value={eventId ? 'i' + eventId : ''}
          onChange={(v) => setEventId(v ? v.slice(1) : '')}
        />
      </Field>

      {!eventId && (
        <>
          <Select
            options={Object.fromEntries(schemas.map((s) => [s.name, s.label]))}
            value={source}
            label="Sample source"
            onChange={(next) => {
              setSource(next)
              setPayloadOverrides({})
            }}
          />
          <textarea
            rows={2}
            aria-label="Sample message"
            placeholder={activeSchema?.sample_event.title || 'Enter a sample message'}
            value={title}
            onChange={(e) => setTitle(e.target.value)}
          />
          <details>
            <summary>Sample event fields</summary>
            <div className="stack slim">
              <Field label="Author">
                <Input
                  value={author}
                  placeholder={activeSchema?.sample_event.author || 'alice'}
                  onChange={setAuthor}
                />
              </Field>
              <Field label="Event type">
                <Input
                  value={eventType}
                  placeholder={activeSchema?.sample_event.event_type || 'message'}
                  onChange={setEventType}
                />
              </Field>
              {activeSchema.fields
                .filter((f) => f.template.includes('event.payload.'))
                .map((f) => (
                  <Field key={f.key} label={f.label}>
                    <Input
                      value={payloadOverrides[f.key] || ''}
                      placeholder={f.sample}
                      onChange={(v) => setPayloadOverrides({ ...payloadOverrides, [f.key]: v })}
                    />
                  </Field>
                ))}
            </div>
          </details>
        </>
      )}

      {isReviewGate && !!step.routes.length && (
        <Field label="Review note" hint="Simulates continuing after a human review pause.">
          <Input value={steering} onChange={setSteering} />
        </Field>
      )}

      {mode === 'step' && previous && !previous.join && !step.join && (
        <Field label="Previous step output">
          <Input value={prevOutput} onChange={setPrevOutput} />
        </Field>
      )}

      {flow.steps.some((s) => ['agent', 'decision', 'shell'].includes(s.runner)) && (
        <details>
          <summary>Simulated step outputs</summary>
          <div className="stack slim">
            {flow.steps.map((s, i) =>
              ['agent', 'decision', 'shell'].includes(s.runner) &&
              (mode === 'workflow' || i <= index) ? (
                <Field key={s.id} label={s.name}>
                  <Input
                    value={sampleOutputs[s.id] ?? ''}
                    onChange={(v) => setSampleOutputs({ ...sampleOutputs, [s.id]: v })}
                  />
                </Field>
              ) : null,
            )}
          </div>
        </details>
      )}

      {Object.keys(vars).length > 0 && (
        <div className="stack slim">
          <h4>Simulated answers & variables</h4>
          {Object.entries(vars).map(([k, opts]) => (
            <Field
              key={k}
              label={k.startsWith('step[') ? conditionFieldName(k, schemas, flow.steps) : k}
            >
              {opts.length ? (
                <Select
                  options={
                    opts.length === 2 && opts[0] === 'true' && opts[1] === 'false'
                      ? { true: 'Yes (true)', false: 'No (false)' }
                      : opts
                  }
                  value={values[k] ?? opts[0]}
                  onChange={(v) => setValues({ ...values, [k]: v })}
                />
              ) : (
                <Input
                  placeholder={k.endsWith('exit_code') ? '0' : ''}
                  value={values[k] || ''}
                  onChange={(v) => setValues({ ...values, [k]: v })}
                />
              )}
            </Field>
          ))}
        </div>
      )}

      <Action run={runPreview}>
        {mode === 'workflow' ? <RouteIcon /> : <FlaskConical />}
        {mode === 'workflow' ? 'Trace workflow' : 'Test step'}
      </Action>

      <div ref={resultRef} />

      {result && !result.valid && (
        <div className="stack slim">
          {result.issues.map((issue, i) => (
            <div className="alert" key={i}>
              Step {issue.step_index + 1} · {issue.message}
            </div>
          ))}
        </div>
      )}

      {result && result.valid && result.mode === 'workflow' && result.trace && (
        <div className="stack slim">
          <div className={result.final_status === 'failed' ? 'alert' : 'success'}>
            <b>
              Outcome · {pretty(result.final_status || 'completed')}
              {result.final_event_status ? ` · Inbox → ${pretty(result.final_event_status)}` : ''}
            </b>
            <small>
              {result.trace.length} {result.trace.length === 1 ? 'turn' : 'turns'} simulated
              {result.truncated ? ' (reached turn limit)' : ''}
            </small>
          </div>

          <div className="trace-list">
            {result.trace.map((t, i) => (
              <div className="trace-card" key={i}>
                <div className="trace-card-head">
                  <span className="number">{t.turn}</span>
                  <span className="cut">{t.step_name}</span>
                  <Badge status={t.runner} label={STEP_TYPES[t.runner].title} />
                </div>
                <small>
                  {t.when ? `Matched ${t.when} → ` : ''}
                  <b>
                    {ROUTE_ACTIONS[t.action as keyof typeof ROUTE_ACTIONS] || pretty(t.action)}
                    {t.target_label ? ` ${t.target_label}` : t.target ? ` ${t.target}` : ''}
                  </b>
                  {t.event_status ? ` · Inbox → ${pretty(t.event_status)}` : ''}
                </small>
                {t.note && <small>{t.note}</small>}
                {Object.keys(t.mapped || {}).length > 0 && (
                  <pre>{JSON.stringify(t.mapped, null, 2)}</pre>
                )}
                {t.joined_output != null ? (
                  <details>
                    <summary>Collected output</summary>
                    <pre>{t.joined_output || '(empty)'}</pre>
                  </details>
                ) : t.runner === 'shell' || t.runner === 'send' ? (
                  <RenderedAction
                    step={flow.steps[t.step_index]}
                    text={t.rendered_prompt}
                    inputs={t.inputs}
                  />
                ) : (
                  t.rendered_prompt && (
                    <details>
                      <summary>Rendered input</summary>
                      <pre>{t.rendered_prompt}</pre>
                    </details>
                  )
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {result && result.valid && result.mode === 'step' && (
        <div className="stack slim">
          <div className={result.failure ? 'alert' : 'success'}>
            <b>
              {result.failure ||
                (step.background
                  ? 'Continue immediately'
                  : result.matched_route
                    ? ROUTE_ACTIONS[result.matched_route.action]
                    : index === flow.steps.length - 1
                      ? 'End workflow'
                      : 'Next step')}{' '}
              {result.matched_route?.target || pretty(result.matched_route?.event_status)}
            </b>
            {!result.failure && <small>{result.matched_route?.when || 'Default path'}</small>}
          </div>
          {result.matched_route?.rendered_feedback && (
            <pre>{result.matched_route.rendered_feedback}</pre>
          )}
          {result.matched_route?.rendered_output && (
            <pre>{result.matched_route.rendered_output}</pre>
          )}
          {result.mapped && Object.keys(result.mapped).length > 0 && (
            <pre>{JSON.stringify(result.mapped, null, 2)}</pre>
          )}
          {result.joined_output != null ? (
            <>
              <b>Collected output</b>
              <pre>{result.joined_output || '(empty)'}</pre>
            </>
          ) : step.runner === 'shell' || step.runner === 'send' ? (
            <RenderedAction
              step={step}
              text={result.rendered_prompt || ''}
              inputs={result.inputs}
            />
          ) : (
            step.runner !== 'condition' &&
            step.runner !== 'wait' &&
            result.rendered_prompt && (
              <>
                <b>Rendered input</b>
                <pre>{result.rendered_prompt}</pre>
              </>
            )
          )}
          {result.questions_payload && (
            <details>
              <summary>Question payload</summary>
              <pre>{JSON.stringify(result.questions_payload, null, 2)}</pre>
            </details>
          )}
        </div>
      )}
    </div>
  )
}
