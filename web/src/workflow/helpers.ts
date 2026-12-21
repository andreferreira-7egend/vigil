import { Bot, GitFork, Send, Sparkles, SquareTerminal, Timer, type LucideIcon } from 'lucide-react'
import { pretty, sourceLabel } from '../api'
import type { AppState, Route, RouteAction, Runner, SourceSchema, Step, Workflow } from '../types'

export const STEP_TYPES: Record<
  Runner,
  { title: string; icon: LucideIcon; color: string; hint: string }
> = {
  decision: {
    title: 'Decision',
    icon: Sparkles,
    color: 'accent',
    hint: 'Ask a model structured questions',
  },
  agent: {
    title: 'Agent',
    icon: Bot,
    color: 'gray',
    hint: 'Give a task to a Conclave agent',
  },
  send: {
    title: 'Send message',
    icon: Send,
    color: 'blue',
    hint: 'Deliver text or a step’s output to another Vigil',
  },
  shell: {
    title: 'Shell',
    icon: SquareTerminal,
    color: 'gray',
    hint: 'Run a command and capture its output',
  },
  condition: {
    title: 'Condition',
    icon: GitFork,
    color: 'teal',
    hint: 'Map source fields and branch with rules',
  },
  wait: {
    title: 'Wait',
    icon: Timer,
    color: 'amber',
    hint: 'Wait for background steps, review or a delay',
  },
}

export const ROUTE_ACTIONS: Record<RouteAction, string> = {
  next: 'Next step',
  goto: 'Go to step',
  pause: 'Wait for review',
  workflow: 'Run workflow',
  exit: 'End workflow',
}

export const EVENT_STATUSES: Record<string, string> = {
  '': 'Keep current status',
  pending: 'Pending',
  in_progress: 'Running',
  review: 'Review',
  done: 'Done',
  ignored: 'Ignored',
  failed: 'Failed',
}

export const ROUTE_EVENT_STATUSES: Record<string, string> = {
  '': 'Keep current status',
  done: 'Done',
  review: 'Review',
  ignored: 'Ignored',
  failed: 'Failed',
}

export const COMMON_EVENT_FIELDS: Record<string, string> = {
  'event.title': 'Title',
  'event.type': 'Event type',
  'event.source': 'Source',
  'event.author': 'Author',
  'event.url': 'Original link',
  'event.occurred_at': 'Occurred at',
  'event.conversation_key': 'Conversation key',
}

export function eventFieldLabels(schemas: SourceSchema[]): Record<string, string> {
  const out: Record<string, string> = { ...COMMON_EVENT_FIELDS }
  for (const schema of schemas) {
    for (const f of schema.fields) {
      const m = /^\{\{\s*([\w.]+)\s*\}\}$/.exec(f.template.trim())
      if (m) {
        out[m[1]] = out[m[1]] ? pretty(f.key) : `${schema.label} · ${f.label}`
      }
    }
  }
  return out
}

export function triggerSources(flow: Workflow, state: AppState): string[] {
  const triggers = state.settings.server.triggers
  return state.source_schemas
    .map((s) => s.name)
    .filter((name) => triggers[name] === flow.slug)
}

export function stepTargetLabel(steps: Step[], target?: string): string {
  if (!target) return ''
  const byId = steps.find((s) => s.id === target)
  if (byId) return byId.name
  const byName = steps.find((s) => s.name.toLowerCase() === target.toLowerCase())
  if (byName) return byName.name
  const asNum = Number(target)
  if (Number.isInteger(asNum) && asNum >= 1 && asNum <= steps.length) {
    return steps[asNum - 1].name
  }
  return target
}

export function stepTargetIndex(steps: Step[], target?: string): number {
  if (!target) return -1
  const byId = steps.findIndex((s) => s.id === target)
  if (byId >= 0) return byId
  const byName = steps.findIndex((s) => s.name.toLowerCase() === target.toLowerCase())
  if (byName >= 0) return byName
  const asNum = Number(target)
  if (Number.isInteger(asNum) && asNum >= 1 && asNum <= steps.length) {
    return asNum - 1
  }
  return -1
}

export function outstandingSteps(steps: Step[]): Step[] {
  let pending: Step[] = []
  for (const step of steps) {
    if (step.background) pending.push(step)
    if (step.join) {
      pending = step.join.includes('*') ? [] : pending.filter((s) => !step.join?.includes(s.id))
    }
  }
  return pending
}

export function availableSteps(steps: Step[]): Step[] {
  const pending = new Set(outstandingSteps(steps))
  return steps.filter((s) => !pending.has(s))
}

export function outputKey(step: Step) {
  return `step[${JSON.stringify(step.id)}].output`
}

function stepVariables(step: Step): Record<string, string[]> {
  const result: Record<string, string[]> = {}
  if (step.join) {
    result.join_status = ['done', 'failed']
    result.failed_steps = []
  }
  if (step.runner === 'shell') {
    result.exit_code = []
    result.stdout = []
    result.stderr = []
  }
  if (step.runner === 'send') result.message_id = []
  for (const q of step.decisions) {
    if (!q.name.trim()) continue
    result[q.name] =
      q.type === 'noul'
        ? ['true', 'false']
        : q.type === 'choice'
          ? q.choices.map(([k]) => k).filter(Boolean)
          : []
    result[q.name + { noul: '_prob', choice: '_conf', score: '_norm' }[q.type]] = []
  }
  for (const o of step.outputs) {
    if (!o.name.trim()) continue
    result[o.name] = o.type === 'enum' ? o.values.map((v) => v.trim()).filter(Boolean) : []
  }
  for (const [key] of step.fields) {
    if (key.trim()) result[key.trim()] = []
  }
  return result
}

export function workflowVariables(steps: Step[]): Record<string, string[]> {
  return Object.fromEntries(
    steps.filter((s) => !s.background).flatMap((s) => Object.entries(stepVariables(s))),
  )
}

export function branchFields(steps: Step[], simulate = false): Record<string, string[]> {
  const fields: Record<string, string[]> = {}
  for (const step of simulate ? steps : availableSteps(steps)) {
    if (!step.background) continue
    const base = `step[${JSON.stringify(step.id)}]`
    if (!simulate) fields[base + '.status'] = ['done', 'failed', 'skipped']
    for (const [key, values] of Object.entries(stepVariables(step))) {
      fields[base + '.vars.' + key] = values
    }
  }
  return fields
}

export function conditionFields(steps: Step[], schemas: SourceSchema[]): Record<string, string[]> {
  const vars = workflowVariables(steps)
  const schemaFields = eventFieldLabels(schemas)
  return {
    ...Object.fromEntries(Object.entries(vars).map(([k, v]) => ['vars.' + k, v])),
    ...branchFields(steps),
    ...Object.fromEntries(Object.keys(schemaFields).map((k) => [k, []])),
    'event.source': schemas.map((s) => s.name),
    prev_output: [],
    total_turns: [],
    steering: [],
  }
}

export const RULE_OPS: Record<string, string> = {
  '==': 'is',
  '!=': 'is not',
  '>': 'greater than',
  '<': 'less than',
  '>=': 'at least',
  '<=': 'at most',
  in: 'contains',
  'not in': 'does not contain',
}

export function conditionFieldName(key: string, schemas: SourceSchema[], steps: Step[]): string {
  const branch = /^step\["([\w-]+)"\]\.(?:vars\.)?(\w+)$/.exec(key)
  if (branch) return `${stepTargetLabel(steps, branch[1])} · ${pretty(branch[2])}`
  const baseLabels: Record<string, string> = {
    ...eventFieldLabels(schemas),
    prev_output: 'Latest output',
    total_turns: 'Turns used',
    steering: 'Review note or feedback',
  }
  if (baseLabels[key]) return baseLabels[key]
  const raw = key.startsWith('vars.') ? key.slice(5) : key
  return pretty(raw)
    .replace(/ prob$/, ' probability')
    .replace(/ conf$/, ' confidence')
    .replace(/ norm$/, ' normalized')
}

export function parseRule(when: string, steps: Step[], schemas: SourceSchema[]) {
  if (!when || when === 'always') return { key: 'always', op: '==', val: '' }
  const test = when.trim()
  const match =
    /^((?:step\["[\w-]+"\])?[\w.]+)(?:\s*\|\s*float)?\s*(==|!=|>=|<=|>|<)\s*("(?:[^"\\]|\\.)*"|'[^']*'|-?\d+(?:\.\d+)?)$/.exec(
      test,
    )
  const contains = /^("(?:[^"\\]|\\.)*") (in|not in) ((?:step\["[\w-]+"\])?[\w.]+)$/.exec(test)
  if (match || contains) {
    const [, raw, op, value] = match ?? ['', contains![3], contains![2], contains![1]]
    const key =
      raw.includes('.') || ['total_turns', 'steering', 'prev_output'].includes(raw)
        ? raw
        : 'vars.' + raw
    if (Object.hasOwn(conditionFields(steps, schemas), key)) {
      try {
        const val = String(value.startsWith('"') ? JSON.parse(value) : value.replace(/^'|'$/g, ''))
        return { key, op, val }
      } catch {
        return { key: 'custom', op: '', val: when }
      }
    }
  }
  return { key: 'custom', op: '', val: when }
}

export function splitClauses(when: string, steps: Step[], schemas: SourceSchema[]) {
  const join = when.includes(' or ') ? ' or ' : ' and '
  const parts = when.split(join)
  const valid = parts.every((part) => parseRule(part, steps, schemas).key !== 'custom')
  return { join, parts: valid ? parts : [when] }
}

export function ruleLabel(route: Route, steps: Step[], schemas: SourceSchema[]): string {
  const { parts, join } = splitClauses(route.when, steps, schemas)
  return parts
    .map((part) => {
      const { key, op, val } = parseRule(part, steps, schemas)
      if (key === 'custom') return val
      if (key === 'always') return 'Otherwise'
      const name = conditionFieldName(key, schemas, steps)
      if (op === '==' && val === 'true') return `${name} is Yes`
      if (op === '==' && val === 'false') return `${name} is No`
      if (op === '!=' && val === 'true') return `${name} is not Yes`
      if (op === '!=' && val === 'false') return `${name} is not No`
      const displayVal = key === 'event.source' ? sourceLabel(schemas, val) : pretty(val)
      return `${name} ${RULE_OPS[op] || op} ${displayVal}`
    })
    .join(join)
}
