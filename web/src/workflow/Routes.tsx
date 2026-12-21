import { useEffect, useState } from 'react'
import { ChevronRight, Plus } from 'lucide-react'
import { pretty } from '../api'
import { Field, Input, Order, Select, Toggle, changeAt } from '../components/ui'
import { useApp } from '../context/AppContext'
import type { Route, Step, Workflow } from '../types'
import {
  ROUTE_ACTIONS,
  ROUTE_EVENT_STATUSES,
  RULE_OPS,
  conditionFieldName,
  conditionFields,
  parseRule,
  ruleLabel,
  splitClauses,
  stepTargetLabel,
  workflowVariables,
} from './helpers'

function RuleBuilder({
  rule,
  steps,
  patch,
}: {
  rule: Route
  steps: Step[]
  patch: (patch: Partial<Route>) => void
}) {
  const { state } = useApp()
  const schemas = state.source_schemas
  const fields = conditionFields(steps, schemas)
  const { parts, join } = splitClauses(rule.when, steps, schemas)
  const [advanced, setAdvanced] = useState(false)
  const custom =
    advanced || parts.some((part) => parseRule(part, steps, schemas).key === 'custom')

  const isNumeric = (key: string, op: string) =>
    ['>', '>=', '<', '<='].includes(op) ||
    key === 'total_turns' ||
    /_(norm|conf|prob)$/.test(key) ||
    steps.some((s) =>
      s.decisions.some(
        (q) =>
          q.type === 'score' &&
          (key === 'vars.' + q.name || key === `step[${JSON.stringify(s.id)}].vars.${q.name}`),
      ),
    )

  const updateParts = (items: string[], op = join) => patch({ when: items.join(op) })

  const sourceLabels = Object.fromEntries(schemas.map((s) => [s.name, s.label]))

  return (
    <>
      {parts.length > 1 && !custom && (
        <Select
          label="Match conditions"
          options={{ ' and ': 'Match all conditions', ' or ': 'Match any condition' }}
          value={join}
          onChange={(op) => updateParts(parts, op)}
        />
      )}
      {(custom ? [rule.when] : parts).map((part, i) => {
        const { key, op, val } = parseRule(part, steps, schemas)
        const writeClause = (field: string, operator: string, value: string) => {
          if (field === 'always') {
            patch({ when: 'always' })
            return
          }
          const num = isNumeric(field, operator)
          const expr = operator.endsWith('in')
            ? `${JSON.stringify(value)} ${operator} ${field}`
            : `${field}${num ? ' | float ' : ' '}${operator} ${
                num ? String(Number(value) || 0) : JSON.stringify(value)
              }`
          updateParts(changeAt(parts, i, expr))
        }
        const num = isNumeric(key, op)
        const fieldOptions = Object.fromEntries(
          Object.keys(fields).map((k) => [k, conditionFieldName(k, schemas, steps)]),
        )
        const valueList = fields[key] || []
        const isBool = valueList.length === 2 && valueList[0] === 'true' && valueList[1] === 'false'

        return (
          <div key={i} className="stack slim">
            <Field label={i ? pretty(join.trim()) : 'If'}>
              <Select
                value={custom ? 'custom' : key}
                options={{ always: 'Always (fallback)', ...fieldOptions, custom: 'Custom Jinja expression' }}
                onChange={(k) => {
                  setAdvanced(k === 'custom')
                  if (k !== 'custom') writeClause(k, '==', fields[k]?.[0] ?? '')
                }}
              />
            </Field>
            {custom ? (
              <Field
                label="Jinja condition"
                hint="Use and, or, in, | lower, or compare numbers with | float."
              >
                <textarea
                  rows={3}
                  value={rule.when}
                  onChange={(e) => patch({ when: e.target.value })}
                />
              </Field>
            ) : (
              key !== 'always' && (
                <div className="row">
                  <Select
                    label="Operator"
                    value={op}
                    options={
                      valueList.length
                        ? { '==': 'is', '!=': 'is not' }
                        : isNumeric(key, '==')
                          ? Object.fromEntries(
                              Object.entries(RULE_OPS).filter(([o]) => !o.endsWith('in')),
                            )
                          : RULE_OPS
                    }
                    onChange={(o) => writeClause(key, o, val)}
                  />
                  {valueList.length && !num ? (
                    <Select
                      label="Compare with"
                      options={
                        key === 'event.source'
                          ? sourceLabels
                          : isBool
                            ? { true: 'Yes', false: 'No' }
                            : Object.fromEntries(valueList.map((v) => [v, pretty(v)]))
                      }
                      value={val}
                      onChange={(v) => writeClause(key, op, v)}
                    />
                  ) : num ? (
                    <input
                      key={key + op}
                      type="number"
                      step="any"
                      aria-label="Compare with"
                      defaultValue={val}
                      onChange={(e) => writeClause(key, op, e.target.value)}
                    />
                  ) : (
                    <Input
                      aria-label="Compare with"
                      value={val}
                      placeholder="Value"
                      onChange={(v) => writeClause(key, op, v)}
                    />
                  )}
                </div>
              )
            )}
            {parts.length > 1 && !custom && (
              <button
                type="button"
                className="link"
                onClick={() => updateParts(parts.filter((_, k) => k !== i))}
              >
                Remove condition
              </button>
            )}
          </div>
        )
      })}
      {!custom && rule.when && rule.when !== 'always' && (
        <button
          type="button"
          className="link"
          onClick={() =>
            updateParts([
              ...parts,
              `event.source == ${JSON.stringify(schemas[0]?.name || 'github')}`,
            ])
          }
        >
          <Plus />
          Add condition
        </button>
      )}
    </>
  )
}

export function RoutesTab({
  flow,
  index,
  change,
  open,
}: {
  flow: Workflow
  index: number
  change: (patch: Partial<Step>) => void
  open?: number
}) {
  const { state } = useApp()
  const step = flow.steps[index]
  const stepsUpToHere = flow.steps.slice(0, index + 1)
  const isReviewGate = (step.runner === 'wait' && !step.seconds && !step.join) || step.pause_after
  const [expanded, setExpanded] = useState(open ?? -1)

  useEffect(() => setExpanded(open ?? -1), [open])

  if (step.background) {
    return (
      <div className="hint">
        This step starts in the background. Add a Wait step to collect its result and set routes
        there, or choose Wait for completion in Configure.
      </div>
    )
  }

  const setRoutes = (routes: Route[]) => change({ routes })
  const otherWorkflows = Object.fromEntries(
    state.workflows.filter((w) => w.slug !== flow.slug).map((w) => [w.slug, w.label]),
  )
  const stepTargets = Object.fromEntries(
    flow.steps.map((s, i) => [s.id, `${i + 1}. ${s.name}`]),
  )

  function addRoute() {
    const fallbackIdx = step.routes.findIndex((r) => r.when === 'always' || !r.when)
    const pos = fallbackIdx < 0 ? step.routes.length : fallbackIdx
    const available = conditionFields(stepsUpToHere, state.source_schemas)
    const ownVars = Object.keys(workflowVariables([step]))
    const field = isReviewGate
      ? 'steering'
      : ownVars[0]
        ? 'vars.' + ownVars[0]
        : step.runner === 'condition'
          ? 'event.source'
          : Object.keys(available)[0]

    const isScore = stepsUpToHere.some((s) =>
      s.decisions.some((q) => q.type === 'score' && 'vars.' + q.name === field),
    )
    const nextRoutes = step.routes.slice()
    nextRoutes.splice(pos, 0, {
      when: isScore
        ? `${field} | float == 0`
        : `${field} == ${JSON.stringify(available[field]?.[0] || '')}`,
      action: 'next',
    })
    setRoutes(nextRoutes)
    setExpanded(pos)
  }

  return (
    <div className="stack">
      {isReviewGate && (
        <div className="hint">
          These rules run after human review. Branch on the review note or edited values in Runs.
        </div>
      )}
      <p>
        Rules are checked in order and the first match wins. If none match, the workflow{' '}
        {index === flow.steps.length - 1 ? 'finishes.' : 'continues to the next step.'}
      </p>

      {step.routes.map((rule, i) => {
        const patch = (p: Partial<Route>) => setRoutes(changeAt(step.routes, i, { ...rule, ...p }))
        const isGoto = rule.action === 'goto'
        const isWorkflow = rule.action === 'workflow'
        const isExit = rule.action === 'exit'
        const resolvedGoto = step.routes[i].target
          ? flow.steps.find((s) => s.id === rule.target)?.id ||
            flow.steps.find((s) => s.name === rule.target)?.id ||
            rule.target
          : flow.steps[0]?.id || ''

        return (
          <div key={i} className="group">
            <button
              type="button"
              className="group-head"
              onClick={() => setExpanded(expanded === i ? -1 : i)}
            >
              <span className="number">{i + 1}</span>
              <div className="cut">
                {ruleLabel(rule, stepsUpToHere, state.source_schemas)}
                <small>
                  {ROUTE_ACTIONS[rule.action]}{' '}
                  {isGoto
                    ? stepTargetLabel(flow.steps, rule.target)
                    : isWorkflow
                      ? otherWorkflows[rule.target || ''] || rule.target
                      : isExit && rule.event_status
                        ? '· ' + (ROUTE_EVENT_STATUSES[rule.event_status] || rule.event_status)
                        : ''}
                </small>
              </div>
              <ChevronRight className={expanded === i ? 'rotate' : ''} />
            </button>

            {expanded === i && (
              <div className="group-body">
                <RuleBuilder rule={rule} steps={stepsUpToHere} patch={patch} />
                <Field label="Then">
                  <Select
                    value={rule.action}
                    options={
                      isReviewGate
                        ? Object.fromEntries(
                            Object.entries(ROUTE_ACTIONS).filter(
                              ([a]) => a !== 'pause' || rule.action === 'pause',
                            ),
                          )
                        : ROUTE_ACTIONS
                    }
                    onChange={(action) =>
                      patch({
                        action: action as Route['action'],
                        target:
                          action === 'goto'
                            ? flow.steps[0]?.id || ''
                            : action === 'workflow'
                              ? Object.keys(otherWorkflows)[0] || ''
                              : '',
                        event_status: '',
                        feedback: '',
                        output: '',
                      })
                    }
                  />
                </Field>

                {isGoto && (
                  <>
                    <Field label="Target step">
                      <Select
                        options={stepTargets}
                        value={resolvedGoto}
                        onChange={(target) => patch({ target })}
                      />
                    </Field>
                    <Toggle
                      label="Resume existing agent session"
                      checked={rule.resume_session !== false}
                      change={(resume_session) => patch({ resume_session })}
                    />
                  </>
                )}

                {isWorkflow && (
                  <Field
                    label="Target workflow"
                    hint="Starts a new run for this item and carries over all variables."
                  >
                    <Select
                      options={
                        Object.keys(otherWorkflows).length
                          ? otherWorkflows
                          : { '': 'Save another workflow first' }
                      }
                      value={rule.target || ''}
                      onChange={(target) => patch({ target })}
                    />
                  </Field>
                )}

                {(isWorkflow || isGoto) && (
                  <Field label="Feedback for target step">
                    <textarea
                      rows={2}
                      placeholder="Optional instructions or {{ vars.notes }}"
                      value={rule.feedback || ''}
                      onChange={(e) => patch({ feedback: e.target.value })}
                    />
                  </Field>
                )}

                {(isWorkflow || isExit || rule.action === 'pause') && (
                  <Field label="Set inbox status">
                    <Select
                      value={rule.event_status || ''}
                      options={ROUTE_EVENT_STATUSES}
                      onChange={(event_status) => patch({ event_status })}
                    />
                  </Field>
                )}

                {isExit && (
                  <Toggle
                    label="Keep final output"
                    checked={rule.keep_output !== false}
                    change={(keep_output) => patch({ keep_output })}
                  />
                )}

                {(isExit || isWorkflow) && (
                  <Field label="Final output template">
                    <Input
                      placeholder="Defaults to step output"
                      value={rule.output || ''}
                      onChange={(output) => patch({ output })}
                    />
                  </Field>
                )}

                <Order
                  list={step.routes}
                  index={i}
                  change={(next) => {
                    setRoutes(next)
                    setExpanded(-1)
                  }}
                />
              </div>
            )}
          </div>
        )
      })}

      <button type="button" className="dashed" onClick={addRoute}>
        <Plus />
        Add route
      </button>
    </div>
  )
}
