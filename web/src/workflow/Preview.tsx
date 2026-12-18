import { useEffect, useRef, useState } from 'react'
import { FlaskConical, Route as RouteIcon } from 'lucide-react'
import { api, encodeWorkflow, fail, pretty } from '../api'
import { Action, Badge, Field, Input, Select } from '../components/ui'
import { useApp } from '../context/AppContext'
import type { ItemSummary, PreviewResult, Workflow } from '../types'
import { ROUTE_ACTIONS, workflowVariables } from './helpers'

export function PreviewTab({ flow, index }: { flow: Workflow; index: number }) {
  const { state } = useApp()
  const schemas = state.source_schemas
  const [mode, setMode] = useState<'workflow' | 'step'>('workflow')
  const [items, setItems] = useState<ItemSummary[]>([])
  const [eventId, setEventId] = useState('')
  const [source, setSource] = useState(schemas[0]?.name || 'github')
  const activeSchema = schemas.find((s) => s.name === source) ?? schemas[0]

  const [title, setTitle] = useState('')
  const [author, setAuthor] = useState('')
  const [eventType, setEventType] = useState('')
  const [payloadOverrides, setPayloadOverrides] = useState<Record<string, string>>({})
  const [values, setValues] = useState<Record<string, string>>({})
  const [prevOutput, setPrevOutput] = useState('')
  const [stepOutput, setStepOutput] = useState('')
  const [steering, setSteering] = useState('')
  const [result, setResult] = useState<PreviewResult>()
  const resultRef = useRef<HTMLDivElement>(null)

  const step = flow.steps[index]
  const isReviewGate = step.pause_after || (step.runner === 'wait' && !step.seconds)
  const vars = workflowVariables(
    mode === 'workflow'
      ? flow.steps
      : flow.steps.slice(0, step.runner === 'condition' ? index : index + 1),
  )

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
    const mergedPayload: Record<string, unknown> = {
      ...(baseSample?.payload || {}),
    }
    for (const [k, v] of Object.entries(payloadOverrides)) {
      if (v) mergedPayload[k] = v
    }
    if (title) {
      if (source === 'slack') mergedPayload.text = title
      else if (source === 'github') mergedPayload.body = title
      else if (source === 'ado') mergedPayload.comment_text = title
    }

    const res = await api<PreviewResult>('workflows/preview', {
      ...encodeWorkflow(flow),
      mode,
      step_index: index,
      event_id: eventId || undefined,
      sample_vars,
      steering,
      reviewed: isReviewGate && !!step.routes.length,
      sample_outputs: { [index]: prevOutput, [index + 1]: stepOutput },
      sample_event: {
        source,
        title: title || baseSample?.title || 'Sample incoming item',
        author: author || baseSample?.author || 'alice',
        event_type: eventType || baseSample?.event_type || 'message',
        url: baseSample?.url || '',
        payload: mergedPayload,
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
          ? 'Walk the full workflow from step 1 with sample answers. No model calls, agents, or inbox changes.'
          : 'Inspect this step’s rendered input, mapped fields, and matched route without calling models or agents.'}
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
              {(activeSchema?.fields || []).slice(0, 4).map((f) => (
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

      {mode === 'step' && index > 0 && (
        <Field label="Previous step output">
          <Input value={prevOutput} onChange={setPrevOutput} />
        </Field>
      )}

      {mode === 'step' && (step.runner === 'agent' || step.runner === 'decision') && (
        <Field label="Sample step output">
          <Input value={stepOutput} onChange={setStepOutput} />
        </Field>
      )}

      {Object.keys(vars).length > 0 && (
        <div className="stack slim">
          <h4>Simulated answers & variables</h4>
          {Object.entries(vars).map(([k, opts]) => (
            <Field key={k} label={k}>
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
                <Input value={values[k] || ''} onChange={(v) => setValues({ ...values, [k]: v })} />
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
          <div className="success">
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
                  <Badge status={t.runner} label={pretty(t.runner)} />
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
                {t.rendered_prompt && (
                  <details>
                    <summary>Rendered input</summary>
                    <pre>{t.rendered_prompt}</pre>
                  </details>
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {result && result.valid && result.mode === 'step' && (
        <div className="stack slim">
          <div className="success">
            <b>
              {result.matched_route
                ? ROUTE_ACTIONS[result.matched_route.action]
                : index === flow.steps.length - 1
                  ? 'End workflow'
                  : 'Next step'}{' '}
              {result.matched_route?.target || pretty(result.matched_route?.event_status)}
            </b>
            <small>{result.matched_route?.when || 'Default path'}</small>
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
          {step.runner !== 'condition' && step.runner !== 'wait' && result.rendered_prompt && (
            <>
              <b>Rendered input</b>
              <pre>{result.rendered_prompt}</pre>
            </>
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
