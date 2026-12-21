export type SourceName = string
export type Pairs = [string, string][]
export type Mapping = [string, string | Record<string, string>]

export type EventStatus = 'pending' | 'in_progress' | 'review' | 'done' | 'ignored' | 'failed'
export type Runner = 'condition' | 'decision' | 'agent' | 'wait' | 'shell' | 'send'
export type RouteAction = 'next' | 'goto' | 'pause' | 'workflow' | 'exit'

export type SourceSettingOption = {
  value: string
  label: string
}

export type SourceSettingDef = {
  key: string
  label: string
  kind: 'text' | 'number' | 'toggle' | 'select' | 'multiselect' | 'tags' | 'secret'
  description: string
  placeholder: string
  options: SourceSettingOption[]
  min: number | null
  max: number | null
  secret_name: string
  advanced: boolean
  show_when: Record<string, string> | null
}

export type SourceFieldDef = {
  key: string
  label: string
  template: string
  sample: string
}

export type SourceAuthFlow = {
  kind: 'none' | 'secret' | 'slack_oauth'
  label: string
  secret_name: string
}

export type SourceSchema = {
  name: string
  label: string
  description: string
  push: boolean
  auth_flow: SourceAuthFlow
  settings: SourceSettingDef[]
  fields: SourceFieldDef[]
  default_message_template: string
  sample_event: {
    event_type: string
    title: string
    author: string
    url: string
    payload: Record<string, unknown>
  }
}

export type Question = {
  name: string
  type: 'noul' | 'choice' | 'score'
  instructions: string
  threshold?: number
  true_description?: string
  false_description?: string
  choices: Pairs
  levels: string[]
}

export type Output = {
  name: string
  type: 'text' | 'enum'
  required: boolean
  description: string
  default: string
  values: string[]
}

export type Route = {
  when: string
  action: RouteAction
  target?: string
  feedback?: string
  output?: string
  resume_session?: boolean
  event_status?: string
  keep_output?: boolean
}

export type ShellSettings = {
  shell: string
  stdin: string
  timeout_seconds: number
  allow_failure: boolean
}

export type SendSettings = {
  host: string
  port: number
  token_name: string
  sender: string
  thread: string
}

export type Step = {
  id: string
  name: string
  runner: Runner
  harness: string
  model: string
  effort: string
  cwd: string
  instructions: string
  prompt: string
  pause_after: boolean
  extra: string[]
  max_repair_turns: number
  decisions: Question[]
  outputs: Output[]
  routes: Route[]
  profile: string
  fields: Mapping[]
  seconds: number
  refresh_context: boolean
  background: boolean
  join: string[] | null
  join_allow_failure: boolean
  shell: ShellSettings
  send: SendSettings
}

export type Workflow = {
  slug: string
  label: string
  description: string
  cwd: string
  max_turns: number
  steps: Step[]
  updated_at?: string
}

export type ModelProfile = {
  label: string
  provider: 'gemini' | 'openai'
  model: string
  base_url: string
  api_key_name: string
  rpm: number
  daily: number
  timeout_seconds: number
  max_input_chars: number
}

export type PollerStatus = {
  is_polling: boolean
  auto_enabled: boolean
  last_poll_at: string | null
  last_error: string | null
  interval_seconds: number
  last_summary: {
    sources?: Record<string, { error?: string; raw: number; inserted: number }>
    dispatched?: Record<string, number>
  }
}

export type AppCounts = {
  inbox: number
  pending: number
  in_progress: number
  review: number
  done: number
  ignored: number
  failed: number
  active_runs: number
}

export type AppState = {
  settings: {
    config_path: string
    data_dir: string
    sources: Record<string, Record<string, any>>
    server: {
      host: string
      port: number
      poll_interval_seconds: number
      auto_poll: boolean
      max_parallel_runs: number
      triggers: Record<string, string>
    }
    models: Record<string, ModelProfile>
  }
  source_schemas: SourceSchema[]
  source_errors: Record<string, string>
  harnesses: string[]
  installed: Record<string, boolean>
  shells: Record<string, string>
  counts: AppCounts
  poller: PollerStatus
  workflows: Workflow[]
  secrets: Record<string, 'saved' | 'missing'>
  env_path: string
  config_path: string
}

export type HarnessModelOption = {
  id: string
  label: string
  efforts: string[]
  effort_baked?: boolean
}

export type HarnessCatalog = {
  source: string
  detail: string
  efforts: string[]
  models: HarnessModelOption[]
}

export type PriorConversationItem = {
  id: number
  title: string
  author: string
  occurred_at: string
  status: EventStatus
  text?: string
  latest_run?: {
    id: number
    workflow_slug: string
    workflow_label: string
    status: string
    final_output: string
    finished_at?: string | null
  } | null
}

export type Item = {
  id: number
  source: string
  title: string
  author: string
  occurred_at: string
  status: EventStatus
  url: string
  event_type: string
  payload: Record<string, any>
  error?: string | null
  conversation_key?: string
  first_seen_at?: string | null
  ready_at?: string | null
  message_count?: number
}

export type ItemSummary = Pick<
  Item,
  | 'id'
  | 'source'
  | 'title'
  | 'author'
  | 'occurred_at'
  | 'status'
  | 'conversation_key'
  | 'ready_at'
  | 'message_count'
>

export type LiveStep = {
  settings: Partial<ShellSettings & SendSettings> & { background?: boolean; join?: string[] }
  step_id: string
  name: string
  runner: Runner
  step_index: number
  status: string
  turn_number: number
  harness: string
  model?: string | null
  effort?: string | null
  conclave_child_id?: string | null
  route_note: string
  rendered_prompt: string
  vars: Record<string, string>
  output_text: string
  outputs: Record<string, Output>
  error?: string | null
  result_file?: string | null
  resume_at?: string | null
  started_at?: string | null
  finished_at?: string | null
  routes: Route[]
  pause_after: boolean
}

export type RouteLogEntry = {
  turn: number
  step_index: number
  step_id?: string
  step_name: string
  when: string
  action: string
  target: string
}

export type Run = {
  id: number
  event_id: number
  workflow_slug: string
  workflow_label: string
  current_step: number
  event_title?: string
  event_source?: string
  created_at: string
  updated_at?: string
  finished_at?: string | null
  status: string
  error?: string | null
  steps: LiveStep[]
  vars: Record<string, string>
  total_turns: number
  max_turns: number
  final_output: string
  route_log: RouteLogEntry[]
}

export type RunSummary = Pick<
  Run,
  'id' | 'event_id' | 'workflow_label' | 'status' | 'created_at' | 'event_title' | 'event_source'
>

export type TranscriptSubtool = {
  name: string
  summary: string
}

export type TranscriptEntry =
  | { kind: 'thought'; text: string; done?: boolean }
  | {
      kind: 'tool'
      name: string
      summary: string
      status: 'running' | 'done' | 'failed'
      input?: unknown
      output?: string
      exit_code?: number | null
      diff?: string[]
      stat?: [number, number] | null
      result_hint?: string
      subtools?: TranscriptSubtool[]
    }
  | { kind: 'message'; text: string }
  | { kind: 'error'; text: string }
  | { kind: 'retry'; text: string }
  | { kind: 'compaction'; text: string; before_tokens?: number | null; after_tokens?: number | null }

export type TranscriptMeta = {
  harness: string
  model?: string | null
  effort?: string | null
  cwd?: string | null
  tokens_used?: number | null
  context_window?: number | null
  cost_usd?: number | null
  activity?: string
  turn_count?: number
}

export type TranscriptPayload = {
  child: string
  meta: TranscriptMeta
  entries: TranscriptEntry[]
}

export type TraceItem = {
  turn: number
  step_index: number
  step_id: string
  step_name: string
  runner: Runner
  inputs: Record<string, string>
  joined_output: string | null
  mapped: Record<string, string>
  rendered_prompt: string
  questions_payload: Record<string, unknown> | null
  action: string
  when: string
  target: string
  target_label: string
  rendered_feedback: string
  rendered_output: string
  event_status: string
  note: string
}

export type PreviewResult = {
  mode: 'step' | 'workflow'
  valid: boolean
  failure?: string
  issues: { step_index: number; field: string; message: string }[]
  rendered_prompt?: string
  questions_payload?: Record<string, unknown> | null
  inputs?: Record<string, string>
  joined_output?: string | null
  mapped?: Record<string, string>
  matched_route?: {
    when: string
    action: RouteAction
    target: string
    rendered_feedback: string
    rendered_output: string
    event_status: string
  } | null
  trace?: TraceItem[]
  final_status?: string
  final_event_status?: string
  final_output?: string
  vars?: Record<string, string>
  truncated?: boolean
}
