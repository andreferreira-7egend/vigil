import type {
  ModelProfile,
  Question,
  Route,
  RouteAction,
  Runner,
  SourceSchema,
  Step,
  Workflow,
} from './types'

export const pretty = (value?: string | null): string =>
  value ? value.replaceAll('_', ' ').replace(/^./, (c) => c.toUpperCase()) : ''

export const slugify = (value: string): string =>
  value
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_|_$/g, '')
    .slice(0, 64)

export function makeStepId(existingIds: Iterable<string> = []): string {
  const used = new Set(existingIds)
  for (let i = 0; i < 32; i++) {
    const candidate = 's_' + Math.random().toString(36).slice(2, 8)
    if (!used.has(candidate)) return candidate
  }
  return 's_' + Date.now().toString(36)
}

export function formatDate(iso?: string | null): string {
  if (!iso) return 'Never'
  const parsed = new Date(iso)
  if (Number.isNaN(parsed.getTime())) return iso
  return parsed.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}

export function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds))
  if (s < 60) return `${s}s`
  const mins = Math.floor(s / 60)
  const rem = s % 60
  if (mins < 60) return rem ? `${mins}m ${rem}s` : `${mins}m`
  const hrs = Math.floor(mins / 60)
  const remMins = mins % 60
  return remMins ? `${hrs}h ${remMins}m` : `${hrs}h`
}

export function sourceLabel(schemas: SourceSchema[], name: string): string {
  return schemas.find((s) => s.name === name)?.label || pretty(name)
}

export function newQuestion(index = 0): Question {
  return {
    name: index <= 1 ? 'needs_reply' : `question_${index}`,
    type: 'noul',
    threshold: 0.5,
    instructions: '',
    true_description: '',
    false_description: '',
    choices: [
      ['yes', ''],
      ['no', ''],
    ],
    levels: ['Low', 'High'],
  }
}

export function newStep(
  runner: Runner,
  name: string,
  existingIds: Iterable<string> = [],
  defaultModelKey = '',
): Step {
  return {
    id: makeStepId(existingIds),
    runner,
    name,
    harness: '',
    profile: runner === 'decision' ? defaultModelKey : '',
    model: '',
    effort: '',
    cwd: '',
    instructions: '',
    prompt: '{{ event_context }}',
    extra: [],
    pause_after: false,
    max_repair_turns: 3,
    outputs: [],
    decisions: [],
    routes: [],
    fields: [],
    seconds: 0,
    refresh_context: false,
  }
}

function normalizeRunnerClient(raw: string): Runner {
  if (raw === 'conclave') return 'agent'
  if (raw === 'gemini_decision') return 'decision'
  if (raw === 'condition' || raw === 'decision' || raw === 'agent' || raw === 'wait') return raw
  return 'agent'
}

function normalizeActionClient(raw: string): RouteAction {
  if (raw === 'pipeline') return 'workflow'
  if (raw === 'next' || raw === 'goto' || raw === 'pause' || raw === 'workflow' || raw === 'exit')
    return raw
  return 'next'
}

export function decodeWorkflow(raw: any): Workflow {
  const usedIds = new Set<string>()
  const steps: Step[] = (raw.steps || []).map((s: any, idx: number) => {
    const runner = normalizeRunnerClient(String(s.runner || 'agent'))
    const id = String(s.id || `step_${idx + 1}`)
    usedIds.add(id)
    const defaults = newStep(runner, String(s.name || `Step ${idx + 1}`))
    return {
      ...defaults,
      ...s,
      id,
      runner,
      harness: String(s.harness || ''),
      model: String(s.model || ''),
      effort: String(s.effort || ''),
      cwd: String(s.cwd || ''),
      instructions: String(s.instructions || ''),
      prompt: String(s.prompt ?? '{{ event_context }}'),
      extra: Array.isArray(s.extra) ? s.extra.map(String) : [],
      profile: String(s.settings?.profile || ''),
      fields: Object.entries(s.settings?.fields || {}) as Step['fields'],
      seconds: Number(s.settings?.seconds || 0),
      refresh_context: Boolean(s.settings?.refresh_context),
      decisions: Object.entries(s.decisions || {}).map(([name, q]: [string, any]) => ({
        ...newQuestion(),
        ...q,
        name,
        choices:
          q.type === 'choice' && q.criteria && typeof q.criteria === 'object'
            ? (Object.entries(q.criteria) as Question['choices'])
            : newQuestion().choices,
        levels:
          q.type === 'score' && Array.isArray(q.criteria) ? q.criteria.map(String) : ['Low', 'High'],
      })),
      outputs: Object.entries(s.outputs || {}).map(([name, o]: [string, any]) => ({
        name,
        type: o.type === 'enum' ? 'enum' : 'text',
        required: o.required !== false,
        description: String(o.description || ''),
        default: String(o.default || ''),
        values: Array.isArray(o.values) ? o.values.map(String) : [],
      })),
      routes: (s.routes || []).map(
        (r: any): Route => ({
          when: String(r.when || 'always'),
          action: normalizeActionClient(String(r.action || 'next')),
          target: String(r.target || ''),
          feedback: String(r.feedback || ''),
          output: String(r.output || ''),
          resume_session: r.resume_session !== false,
          event_status: String(r.event_status || ''),
          keep_output: r.keep_output !== false,
        }),
      ),
    }
  })

  return {
    slug: String(raw.slug || ''),
    label: String(raw.label || raw.slug || ''),
    description: String(raw.description || ''),
    cwd: String(raw.cwd || ''),
    max_turns: Number(raw.max_turns || 12),
    updated_at: raw.updated_at,
    steps,
  }
}

export function pairsToObject<T>(rows: [string, T][]): Record<string, T> {
  const keys = rows.map(([k]) => k.trim())
  if (keys.some((k) => !k) || new Set(keys).size !== keys.length) {
    throw new Error('Each field needs a unique, non-empty name.')
  }
  return Object.fromEntries(rows.map(([k, v]) => [k.trim(), v]))
}

export function encodeWorkflow(flow: Workflow) {
  return {
    slug: flow.slug,
    label: flow.label,
    description: flow.description,
    cwd: flow.cwd,
    max_turns: flow.max_turns,
    steps: flow.steps.map(({ profile, fields, seconds, refresh_context, decisions, ...s }) => ({
      ...s,
      settings:
        s.runner === 'decision'
          ? { profile }
          : s.runner === 'condition'
            ? { fields: pairsToObject(fields) }
            : s.runner === 'wait'
              ? { seconds, refresh_context }
              : {},
      decisions: decisions.map(({ levels, choices, ...q }) => ({
        ...q,
        criteria:
          q.type === 'choice'
            ? pairsToObject(choices)
            : q.type === 'score'
              ? levels
              : {
                  true_description: q.true_description || '',
                  false_description: q.false_description || '',
                },
      })),
    })),
  }
}

export type NoticeAction = {
  label: string
  run: () => void | Promise<void>
}

export const notify = (
  message: string,
  kind: 'ok' | 'error' | 'warning' = 'ok',
  action?: NoticeAction,
) => {
  window.dispatchEvent(new CustomEvent('notice', { detail: { message, kind, action } }))
}

export const fail = (err: unknown) => {
  notify(err instanceof Error ? err.message : String(err), 'error')
}

export async function api<T = any>(path: string, body?: unknown, method?: string): Promise<T> {
  const res = await fetch('/api/' + path, {
    method: method ?? (body === undefined ? 'GET' : 'POST'),
    headers: body !== undefined ? { 'Content-Type': 'application/json' } : {},
    body: body !== undefined ? JSON.stringify(body) : undefined,
  })
  const data = await res.json().catch(() => ({}))
  if (!res.ok) throw new Error(data.error || res.statusText)
  return data as T
}

export const updateConfig = (updates: Record<string, unknown>) => api('config', { updates })

export const navigate = (path: string) => {
  location.hash = path
}

export const MODEL_TEMPLATES: Record<string, ModelProfile> = {
  gemini_1: {
    label: 'Gemini Decisions 1',
    provider: 'gemini',
    model: 'gemini-decision-1',
    base_url: 'https://generativelanguage.googleapis.com',
    api_key_name: 'GEMINI_API_KEY',
    rpm: 5,
    daily: 0,
    timeout_seconds: 30,
    max_input_chars: 12000,
  },
  gemini_2: {
    label: 'Gemini Decisions 2',
    provider: 'gemini',
    model: 'gemini-decision-2',
    base_url: 'https://generativelanguage.googleapis.com',
    api_key_name: 'GEMINI_API_KEY',
    rpm: 5,
    daily: 0,
    timeout_seconds: 30,
    max_input_chars: 12000,
  },
  ollama: {
    label: 'Local Ollama',
    provider: 'openai',
    model: 'llama3.2',
    base_url: 'http://127.0.0.1:11434/v1',
    api_key_name: '',
    rpm: 0,
    daily: 0,
    timeout_seconds: 90,
    max_input_chars: 12000,
  },
  openai_compat: {
    label: 'OpenAI-compatible',
    provider: 'openai',
    model: 'gpt-4o-mini',
    base_url: 'https://api.openai.com/v1',
    api_key_name: 'OPENAI_API_KEY',
    rpm: 20,
    daily: 0,
    timeout_seconds: 45,
    max_input_chars: 12000,
  },
}
