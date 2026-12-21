import { useState } from 'react'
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
  MultiSelect,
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
import { SecretEditorModal, SecretLinkCard } from '../pages/EnvironmentPage'
import { TemplateInput } from './TemplateInput'
import { availableSteps, stepTargetLabel } from './helpers'

function parseHostPort(raw: string): { host: string; port: number } | null {
  const value = raw.trim()
  const bracketed = /^\[([^\]]+)\]:(\d+)$/.exec(value)
  const plain =
    !value.includes('[') && value.indexOf(':') === value.lastIndexOf(':')
      ? /^([^:]+):(\d+)$/.exec(value)
      : null
  const match = bracketed ?? plain
  if (!match) return null
  const port = Number(match[2])
  if (!Number.isInteger(port) || port < 1 || port > 65535) return null
  return { host: match[1].trim(), port }
}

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
  const isShell = step.runner === 'shell'
  const isSend = step.runner === 'send'
  const before = flow.steps.slice(0, index)
  const previous = availableSteps(before)
  const background = before.filter((s) => s.background)
  const shell = step.shell
  const send = step.send
  const setShell = (patch: Partial<Step['shell']>) => change({ shell: { ...shell, ...patch } })
  const setSend = (patch: Partial<Step['send']>) => change({ send: { ...send, ...patch } })
  const [addingModel, setAddingModel] = useState(false)
  const [addingSecret, setAddingSecret] = useState(false)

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

      {isSend && (
        <Field
          label="Receiving Vigil"
          hint="Address reachable over a trusted network or tunnel. Defaults to port 8788 (or enter host:port)."
        >
          <Input
            value={send.host}
            placeholder="IP address or hostname"
            onChange={(host) => setSend({ host })}
            onBlur={() => {
              const parsed = parseHostPort(send.host)
              if (parsed) setSend(parsed)
            }}
          />
        </Field>
      )}

      {isShell && (
        <>
          <Field label="Shell" hint={state.shells[shell.shell]}>
            <Select
              value={shell.shell}
              options={{
                ...Object.fromEntries(Object.keys(state.shells).map((name) => [name, name])),
                ...(!state.shells[shell.shell]
                  ? { [shell.shell]: shell.shell + ' · Not installed' }
                  : {}),
              }}
              onChange={(name) => setShell({ shell: name })}
            />
          </Field>
          {!state.shells[shell.shell] && (
            <small className="alert">
              Choose an installed shell or install {shell.shell} before running.
            </small>
          )}
          <TemplateInput
            label="Command"
            kind="command"
            value={step.prompt}
            previous={previous}
            onChange={(prompt) => change({ prompt })}
          />
          <small>
            Inserted variables use <code>shellquote</code>. Place them outside quotes, or pass
            untrusted text through standard input.
          </small>
          <TemplateInput
            label="Standard input"
            kind="stdin"
            value={shell.stdin}
            previous={previous}
            onChange={(stdin) => setShell({ stdin })}
          />
          <div className="hint">
            Runs on this machine with your permissions.{' '}
            {step.background
              ? 'Collect the output and exit code with a Wait step.'
              : 'The next step gets standard output. Enable Continue on nonzero exit to route on failures.'}
          </div>
        </>
      )}

      {(isDecision || isAgent || isSend) && (
        <TemplateInput
          label={isSend ? 'Message' : isDecision ? 'Input sent to model' : 'Prompt'}
          kind={isSend ? 'message' : 'prompt'}
          value={step.prompt}
          previous={previous}
          onChange={(prompt) => change({ prompt })}
        />
      )}

      {isSend && (
        <>
          <Field label="Shared token" hint="Pick the secret that matches the receiver’s token.">
            <Select
              value={send.token_name}
              options={{
                '': 'No token',
                ...Object.fromEntries(
                  ['VIGIL_TOKEN', ...Object.keys(state.secrets), send.token_name]
                    .filter(Boolean)
                    .map((name) => [name, name]),
                ),
                '@new': '+ New token secret',
              }}
              onChange={(token_name) => {
                if (token_name === '@new') setAddingSecret(true)
                else setSend({ token_name })
              }}
            />
          </Field>
          {send.token_name && <SecretLinkCard name={send.token_name} />}
          {addingSecret && (
            <SecretEditorModal
              initial=""
              close={() => setAddingSecret(false)}
              onSave={(token_name) => setSend({ token_name })}
            />
          )}
          <div className="hint">
            Enable Vigil messages in Sources on the receiving machine. A token authenticates
            delivery. Use an encrypted tunnel for private text.
          </div>
        </>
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
              value={step.join ? 'join' : step.seconds ? 'delay' : 'manual'}
              options={{
                manual: 'After human review',
                delay: 'After a delay',
                join: 'After background steps finish',
              }}
              onChange={(v) =>
                change({
                  seconds: v === 'delay' ? 60 : 0,
                  join: v === 'join' ? ['*'] : null,
                  refresh_context: false,
                })
              }
            />
          </Field>
          {step.join ? (
            <>
              <Field label="Wait for">
                <Select
                  value={step.join.includes('*') ? 'all' : 'selected'}
                  options={{ all: 'All outstanding steps', selected: 'Selected steps' }}
                  onChange={(v) =>
                    change({ join: v === 'all' ? ['*'] : background.map((s) => s.id) })
                  }
                />
              </Field>
              {!step.join.includes('*') && (
                <MultiSelect
                  options={[
                    ...background.map((s) => ({ value: s.id, label: s.name })),
                    ...step.join
                      .filter((id) => id !== '*' && !background.some((s) => s.id === id))
                      .map((id) => ({
                        value: id,
                        label: `${stepTargetLabel(flow.steps, id)} · Unavailable`,
                      })),
                  ]}
                  value={step.join}
                  onChange={(join) => change({ join })}
                />
              )}
              {(!background.length ||
                !step.join.length ||
                step.join.some((id) => id !== '*' && !background.some((s) => s.id === id))) && (
                <div className="alert">Choose an earlier step set to Continue immediately.</div>
              )}
              <Toggle
                label="Continue if a step failed"
                checked={step.join_allow_failure}
                change={(join_allow_failure) => change({ join_allow_failure })}
                hint="Use Join status in Routes to handle failures. Otherwise a failed step stops the run."
              />
              <p>
                Results follow workflow order. The next step can use the combined output or choose a
                single step by name.
              </p>
            </>
          ) : step.seconds > 0 ? (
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

      {(isDecision || isAgent || isSend || isShell) && (
        <Field
          label="When to continue"
          hint={
            step.background
              ? 'The next step can use the same input. Add a Wait step wherever you need these results.'
              : step.routes.length || step.pause_after
                ? 'Move routes or review to a Wait step to run this action in the background.'
                : 'Wait for the result, or let the next step start while this one runs.'
          }
        >
          <Select
            value={step.background ? 'now' : 'finished'}
            options={{
              finished: 'Wait for completion',
              ...(!step.routes.length && !step.pause_after ? { now: 'Continue immediately' } : {}),
            }}
            onChange={(v) => change({ background: v === 'now' })}
          />
        </Field>
      )}

      {(isDecision || isAgent || isSend || isShell) && (
        <details>
          <summary>
            <Settings2 />
            Advanced settings
          </summary>
          <div className="stack">
            {isSend && (
              <>
                <Field label="Message port">
                  <NumberBox
                    min={1}
                    max={65535}
                    value={send.port}
                    onChange={(port) => setSend({ port })}
                  />
                </Field>
                <Field label="Sender name">
                  <Input
                    value={send.sender}
                    placeholder="Defaults to sender IP"
                    onChange={(sender) => setSend({ sender })}
                  />
                </Field>
                <Field
                  label="Thread template"
                  hint="Use the same value to group related messages. Leave blank to continue an incoming Vigil thread or start a new one."
                >
                  <Input
                    value={send.thread}
                    placeholder="{{ event.conversation_key }}"
                    onChange={(thread) => setSend({ thread })}
                  />
                </Field>
              </>
            )}
            {isShell && (
              <>
                <Field label="Timeout in seconds">
                  <NumberBox
                    value={shell.timeout_seconds}
                    min={1}
                    max={86400}
                    onChange={(timeout_seconds) => setShell({ timeout_seconds })}
                  />
                </Field>
                <Toggle
                  label="Continue on nonzero exit"
                  hint="Evaluate routes even when the command fails."
                  checked={shell.allow_failure}
                  change={(allow_failure) => setShell({ allow_failure })}
                />
              </>
            )}
            {isDecision && (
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
            )}
            {(isAgent || isShell) && (
              <Field label="Working directory">
                <Input
                  value={step.cwd}
                  placeholder={flow.cwd || 'Workflow default'}
                  onChange={(cwd) => change({ cwd })}
                />
              </Field>
            )}
            {isAgent && (
              <Field label="Extra harness arguments (one per line)">
                <textarea
                  rows={2}
                  value={step.extra.join('\n')}
                  onChange={(e) => change({ extra: e.target.value.split('\n') })}
                />
              </Field>
            )}
            {!step.background && (
              <Toggle
                label="Pause for human review after this step"
                checked={step.pause_after}
                change={(pause_after) => change({ pause_after })}
              />
            )}
            <small>
              Stable step ID: <code>{step.id}</code>
            </small>
          </div>
        </details>
      )}
    </div>
  )
}
