import { useRef, useState } from 'react'
import {
  ArrowUpRight,
  Box,
  Braces,
  Check,
  ChevronRight,
  CircleCheck,
  Gauge,
  List,
  Plus,
  Settings2,
  Trash2,
} from 'lucide-react'
import { newQuestion } from '../api'
import { HarnessPicker } from '../components/HarnessPicker'
import {
  Field,
  IconButton,
  Input,
  KeyValues,
  Logo,
  NumberBox,
  Order,
  Select,
  TagInput,
  Toggle,
  changeAt,
} from '../components/ui'
import { useApp } from '../context/AppContext'
import { ModelEditorModal } from '../pages/ModelsPage'
import type { Output, Question, Step, Workflow } from '../types'
import { Mappings } from './Mappings'
import { eventFieldLabels, workflowVariables } from './helpers'

const QUESTION_TYPES = {
  noul: 'Yes / No',
  choice: 'Choice',
  score: 'Score',
}

const QUESTION_ICONS = {
  noul: CircleCheck,
  choice: List,
  score: Gauge,
}

function QuestionsEditor({
  list,
  change,
}: {
  list: Question[]
  change: (next: Question[]) => void
}) {
  const [active, setActive] = useState(-1)

  function add() {
    let idx = list.length + 1
    while (list.some((q) => q.name === newQuestion(idx).name)) idx++
    change([...list, newQuestion(idx)])
    setActive(list.length)
  }

  return (
    <div className="stack slim">
      <h4>
        Questions <span className="count">{list.length}</span>
      </h4>
      {!list.length && (
        <p>Ask a yes/no question, classify into named choices, or score on a rubric scale.</p>
      )}
      {list.map((q, i) => {
        const Icon = QUESTION_ICONS[q.type]
        const patch = (p: Partial<Question>) => change(changeAt(list, i, { ...q, ...p }))
        const extra = q.name + { noul: '_prob', choice: '_conf', score: '_norm' }[q.type]
        return (
          <div key={i} className={'group ' + (active === i ? 'open' : '')}>
            <button
              type="button"
              className="group-head"
              onClick={() => setActive(active === i ? -1 : i)}
              aria-expanded={active === i}
            >
              <Icon className="q-icon" />
              <span className="cut">{q.name || 'New question'}</span>
              <span className={'tag ' + q.type}>{QUESTION_TYPES[q.type]}</span>
              <ChevronRight className={active === i ? 'rotate' : ''} />
            </button>

            {active === i && (
              <div className="group-body">
                <Field label="Save answer as">
                  <Input value={q.name} onChange={(name) => patch({ name })} />
                </Field>
                <Field label="Answer type">
                  <Select
                    value={q.type}
                    options={QUESTION_TYPES}
                    onChange={(type) => patch({ type: type as Question['type'] })}
                  />
                </Field>
                <Field label="Question">
                  <textarea
                    rows={3}
                    value={q.instructions}
                    placeholder="What should the model decide?"
                    onChange={(e) => patch({ instructions: e.target.value })}
                  />
                </Field>
                {q.type === 'noul' ? (
                  <>
                    <Field label="Yes means">
                      <textarea
                        rows={2}
                        value={q.true_description || ''}
                        onChange={(e) => patch({ true_description: e.target.value })}
                      />
                    </Field>
                    <Field label="No means">
                      <textarea
                        rows={2}
                        value={q.false_description || ''}
                        onChange={(e) => patch({ false_description: e.target.value })}
                      />
                    </Field>
                    <Field
                      label="Yes threshold"
                      hint="Probabilities at or above this threshold return Yes."
                    >
                      <NumberBox
                        value={q.threshold ?? 0.5}
                        onChange={(threshold) => patch({ threshold })}
                        max={1}
                        step={0.05}
                      />
                    </Field>
                  </>
                ) : q.type === 'choice' ? (
                  <>
                    <p>Add each option key and describe when the model should select it.</p>
                    <KeyValues
                      rows={q.choices}
                      change={(choices) => patch({ choices })}
                      labels={['Key', 'Description']}
                      add="Add option"
                    />
                  </>
                ) : (
                  <>
                    <p>Order rubric levels from low to high (scored 0 to N−1).</p>
                    {q.levels.map((v, k) => (
                      <div className="row" key={k}>
                        <span>{k}</span>
                        <Input
                          value={v}
                          onChange={(s) => patch({ levels: changeAt(q.levels, k, s) })}
                        />
                        <IconButton
                          title="Remove level"
                          icon={Trash2}
                          disabled={q.levels.length <= 2}
                          click={() => patch({ levels: q.levels.filter((_, j) => k !== j) })}
                        />
                      </div>
                    ))}
                    <button
                      type="button"
                      className="link"
                      onClick={() => patch({ levels: [...q.levels, ''] })}
                    >
                      <Plus />
                      Add level
                    </button>
                  </>
                )}
                <div className="hint">
                  Saved as <code>vars.{q.name || 'answer'}</code> and{' '}
                  <code>vars.{extra}</code> (
                  {q.type === 'score'
                    ? 'normalized score'
                    : q.type === 'choice'
                      ? 'confidence'
                      : 'probability'}
                  , 0–1).
                </div>
                <div className="row between">
                  <button type="button" className="link" onClick={() => setActive(-1)}>
                    <Check />
                    Done
                  </button>
                  <Order
                    index={i}
                    list={list}
                    change={(a) => {
                      change(a)
                      setActive(-1)
                    }}
                  />
                </div>
              </div>
            )}
          </div>
        )
      })}
      <button type="button" className="dashed" onClick={add}>
        <Plus />
        Add question
      </button>
    </div>
  )
}

function OutputsEditor({
  list,
  change,
}: {
  list: Output[]
  change: (next: Output[]) => void
}) {
  const [active, setActive] = useState(-1)
  return (
    <div className="stack slim">
      <h4>
        Structured outputs <span className="count">{list.length}</span>
      </h4>
      <p>
        {list.length
          ? 'The agent writes a JSON file validated before routing. Missing fields trigger automatic repair turns.'
          : 'By default the agent returns prose. Add named outputs to branch on its answer.'}
      </p>
      {list.map((o, i) => {
        const patch = (p: Partial<Output>) => change(changeAt(list, i, { ...o, ...p }))
        return (
          <div className="group" key={i}>
            <button
              type="button"
              className="group-head"
              onClick={() => setActive(active === i ? -1 : i)}
            >
              <Braces />
              <span className="cut">{o.name || 'output'}</span>
              <span className="tag">{o.type}</span>
              <ChevronRight className={active === i ? 'rotate' : ''} />
            </button>
            {active === i && (
              <div className="group-body">
                <Field label="Variable name">
                  <Input value={o.name} onChange={(name) => patch({ name })} />
                </Field>
                <Field label="Type">
                  <Select
                    options={{ text: 'Free text', enum: 'One of a list' }}
                    value={o.type}
                    onChange={(type) => patch({ type: type as Output['type'] })}
                  />
                </Field>
                {o.type === 'enum' && (
                  <Field label="Allowed values">
                    <TagInput
                      value={o.values}
                      placeholder="Type a value and press Enter"
                      onChange={(values) => patch({ values })}
                    />
                  </Field>
                )}
                <Field label="Instructions for this value">
                  <textarea
                    rows={2}
                    value={o.description}
                    onChange={(e) => patch({ description: e.target.value })}
                  />
                </Field>
                <Toggle
                  label="Required"
                  checked={o.required}
                  change={(required) => patch({ required })}
                />
                <Field label="Default when missing">
                  <Input value={o.default} onChange={(v) => patch({ default: v })} />
                </Field>
                <div className="hint">
                  Available in routes and later steps as <code>vars.{o.name || 'result'}</code>.
                </div>
                <Order
                  index={i}
                  list={list}
                  change={(a) => {
                    change(a)
                    setActive(-1)
                  }}
                />
              </div>
            )}
          </div>
        )
      })}
      <button
        type="button"
        className="dashed"
        onClick={() => {
          change([
            ...list,
            {
              name: list.length ? `result_${list.length + 1}` : 'summary',
              type: 'text',
              required: true,
              values: [],
              description: '',
              default: '',
            },
          ])
          setActive(list.length)
        }}
      >
        <Plus />
        Add output
      </button>
    </div>
  )
}

function PromptInput({
  step,
  change,
  previous,
}: {
  step: Step
  change: (patch: Partial<Step>) => void
  previous: Step[]
}) {
  const { state } = useApp()
  const trimmed = step.prompt.trim()
  const detectedMode =
    trimmed === '{{ event_context }}'
      ? 'event'
      : trimmed === '{{ prev_output }}'
        ? 'prev'
        : 'custom'
  const [forceCustom, setForceCustom] = useState(false)
  const mode = forceCustom ? 'custom' : detectedMode
  const [pickerOpen, setPickerOpen] = useState(false)
  const textareaRef = useRef<HTMLTextAreaElement>(null)

  const vars = [
    'event_context',
    'previous_messages',
    'event.messages',
    'conversation.prior_runs',
    ...Object.keys(eventFieldLabels(state.source_schemas)),
    'prev_output',
    'step_outputs',
    'steering',
    ...Object.keys(workflowVariables(previous)).map((k) => 'vars.' + k),
  ]

  function insertVar(key: string) {
    const el = textareaRef.current
    const token = `{{ ${key} }}`
    if (!el) {
      change({ prompt: step.prompt + token })
      return
    }
    const start = el.selectionStart
    change({ prompt: el.value.slice(0, start) + token + el.value.slice(el.selectionEnd) })
    setPickerOpen(false)
    requestAnimationFrame(() => {
      el.focus()
      el.setSelectionRange(start + token.length, start + token.length)
    })
  }

  return (
    <div className="prompt-wrap">
      <div className="row between">
        <h4>{step.runner === 'decision' ? 'Input sent to model' : 'Prompt'}</h4>
        {mode === 'custom' && (
          <button type="button" className="link" onClick={() => setPickerOpen(!pickerOpen)}>
            <Braces />
            Insert variable
          </button>
        )}
      </div>

      <Select
        label="Input source"
        value={mode}
        options={{
          event: 'Full incoming item (recommended)',
          ...(previous.length ? { prev: 'Previous step output' } : {}),
          custom: 'Custom template',
        }}
        onChange={(next) => {
          if (next === 'event') {
            setForceCustom(false)
            change({ prompt: '{{ event_context }}' })
          } else if (next === 'prev') {
            setForceCustom(false)
            change({ prompt: '{{ prev_output }}' })
          } else {
            setForceCustom(true)
          }
        }}
      />

      {mode === 'custom' && (
        <>
          <textarea
            className="prompt"
            aria-label="Input template"
            ref={textareaRef}
            rows={step.runner === 'decision' ? 3 : 5}
            value={step.prompt}
            onChange={(e) => change({ prompt: e.target.value })}
          />
          {pickerOpen && (
            <div className="variable-list">
              {vars.map((v) => (
                <button type="button" key={v} onClick={() => insertVar(v)}>
                  {v}
                </button>
              ))}
            </div>
          )}
        </>
      )}
    </div>
  )
}

export function ConfigureTab({
  flow,
  index,
  change,
  manageModels,
}: {
  flow: Workflow
  index: number
  change: (patch: Partial<Step>) => void
  manageModels: () => void
}) {
  const { state } = useApp()
  const step = flow.steps[index]
  const models = state.settings.models
  const spec = models[step.profile]
  const isDecision = step.runner === 'decision'
  const isAgent = step.runner === 'agent'
  const [addingModel, setAddingModel] = useState(false)

  return (
    <div className="stack configure">
      <Field label="Step name">
        <Input value={step.name} onChange={(name) => change({ name })} />
      </Field>

      {isDecision && (
        <div className="stack slim">
          <div className="row between">
            <h4>Decision model</h4>
            <button type="button" className="link" onClick={manageModels}>
              Manage <ArrowUpRight />
            </button>
          </div>
          {Object.keys(models).length > 0 ? (
            <Select
              label="Decision model"
              icon={spec?.provider === 'gemini' ? <Logo source="gemini" /> : <Box size={17} />}
              options={{
                ...(!spec ? { '': 'Choose a model' } : {}),
                ...Object.fromEntries(Object.entries(models).map(([k, v]) => [k, v.label])),
                '@new': '+ Add model',
              }}
              value={spec ? step.profile : ''}
              onChange={(profile) => {
                if (profile === '@new') setAddingModel(true)
                else change({ profile, model: '' })
              }}
            />
          ) : (
            <button type="button" className="dashed" onClick={() => setAddingModel(true)}>
              <Plus />
              Add decision model
            </button>
          )}
          {spec ? (
            <small>
              {step.model || spec.model}
              {spec.rpm ? ` · ${spec.rpm} req/min` : ''}
              {spec.daily ? ` · ${spec.daily} req/day` : ''}
            </small>
          ) : (
            <small>Connect Gemini Decisions, Ollama, or any OpenAI-compatible model.</small>
          )}
          {spec?.api_key_name && state.secrets[spec.api_key_name] === 'missing' && (
            <small className="alert">
              Add {spec.api_key_name} in Environment before running this step.
            </small>
          )}
          {addingModel && (
            <ModelEditorModal
              id=""
              close={() => setAddingModel(false)}
              onSave={(profile) => change({ profile, model: '' })}
            />
          )}
        </div>
      )}

      {isAgent && (
        <>
          <HarnessPicker step={step} change={change} />
          <div className="hint">
            Agents can run shell commands and modify files autonomously. Place a Wait step before
            untrusted items if you want manual approval.
          </div>
          <Field label="Instructions">
            <textarea
              rows={3}
              value={step.instructions}
              placeholder="Tell the agent what to investigate, summarize, or fix…"
              onChange={(e) => change({ instructions: e.target.value })}
            />
          </Field>
        </>
      )}

      {(isDecision || isAgent) && (
        <PromptInput step={step} previous={flow.steps.slice(0, index)} change={change} />
      )}

      {isDecision && (
        <QuestionsEditor list={step.decisions} change={(decisions) => change({ decisions })} />
      )}

      {isAgent && (
        <>
          <OutputsEditor list={step.outputs} change={(outputs) => change({ outputs })} />
          {!!step.outputs.length && (
            <Field
              label="Repair attempts"
              hint="If required outputs are missing or invalid, the agent gets follow-up turns in the same session before pausing for review."
            >
              <NumberBox
                value={step.max_repair_turns}
                onChange={(max_repair_turns) => change({ max_repair_turns })}
              />
            </Field>
          )}
        </>
      )}

      {step.runner === 'condition' && (
        <>
          <p>
            Condition steps run locally with zero model calls. Map fields across sources here, then
            add branching rules in the Routes tab.
          </p>
          <Mappings fields={step.fields} change={(fields) => change({ fields })} />
        </>
      )}

      {step.runner === 'wait' && (
        <>
          <Field label="Resume when">
            <Select
              value={step.seconds ? 'delay' : 'manual'}
              options={{ manual: 'After human review', delay: 'After a delay' }}
              onChange={(v) => change({ seconds: v === 'delay' ? 60 : 0 })}
            />
          </Field>
          {step.seconds > 0 ? (
            <>
              <Field
                label="Delay in seconds"
                hint="Up to 24 hours. Wait deadlines are saved to SQLite and resume automatically after a server restart."
              >
                <NumberBox
                  value={step.seconds}
                  min={1}
                  max={86400}
                  onChange={(seconds) => change({ seconds })}
                />
              </Field>
              <Toggle
                label="Refresh conversation messages when wait finishes"
                hint="Re-fetch the latest thread replies or comments from the source before the next step runs."
                checked={step.refresh_context}
                change={(refresh_context) => change({ refresh_context })}
              />
            </>
          ) : (
            <p>
              The run pauses and marks the item for review until you continue, redirect, or stop it
              in Runs.
            </p>
          )}
        </>
      )}

      {(isDecision || isAgent) && (
        <details>
          <summary>
            <Settings2 />
            Advanced settings
          </summary>
          <div className="stack">
            {isDecision ? (
              <>
                <Field label="Override model ID">
                  <Input
                    value={step.model}
                    placeholder={spec?.model}
                    onChange={(model) => change({ model })}
                  />
                </Field>
                <Field label="Extra instructions">
                  <textarea
                    rows={3}
                    value={step.instructions}
                    onChange={(e) => change({ instructions: e.target.value })}
                  />
                </Field>
              </>
            ) : (
              <>
                <Field label="Working directory">
                  <Input
                    value={step.cwd}
                    placeholder={flow.cwd || 'Workflow default'}
                    onChange={(cwd) => change({ cwd })}
                  />
                </Field>
                <Field label="Extra harness arguments (one per line)">
                  <textarea
                    rows={2}
                    value={step.extra.join('\n')}
                    onChange={(e) => change({ extra: e.target.value.split('\n') })}
                  />
                </Field>
              </>
            )}
            <Toggle
              label="Pause for human review after this step"
              checked={step.pause_after}
              change={(pause_after) => change({ pause_after })}
            />
            <small>
              Stable step ID: <code>{step.id}</code>
            </small>
          </div>
        </details>
      )}
    </div>
  )
}
