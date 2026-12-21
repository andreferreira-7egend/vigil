import { useRef, useState } from 'react'
import { Braces } from 'lucide-react'
import { Select } from '../components/ui'
import { useApp } from '../context/AppContext'
import type { Step } from '../types'
import {
  branchFields,
  conditionFieldName,
  eventFieldLabels,
  outputKey,
  workflowVariables,
} from './helpers'

export function TemplateInput({
  label,
  value,
  previous,
  onChange,
  kind = 'prompt',
}: {
  label: string
  value: string
  previous: Step[]
  onChange: (value: string) => void
  kind?: 'prompt' | 'message' | 'command' | 'stdin'
}) {
  const { state } = useApp()
  const [custom, setCustom] = useState(false)
  const [pickerOpen, setPickerOpen] = useState(false)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const command = kind === 'command'
  const earlier = Object.fromEntries(previous.map((s) => [outputKey(s), 'Output · ' + s.name]))
  const options: Record<string, string> = {
    ...(kind === 'stdin' ? { '': 'None' } : {}),
    ...(previous.length ? { '{{ prev_output }}': 'Previous step output' } : {}),
    '{{ event_message }}': 'Incoming message text',
    '{{ event_context }}': 'Full incoming item',
    ...Object.fromEntries(Object.entries(earlier).map(([key, name]) => [`{{ ${key} }}`, name])),
  }
  const editing = command || custom || !Object.hasOwn(options, value)
  const fields = eventFieldLabels(state.source_schemas)
  const vars = [
    ...(previous.length ? ['prev_output', ...Object.keys(earlier)] : []),
    ...Object.keys(branchFields(previous)),
    'event_message',
    'event_context',
    ...Object.keys(workflowVariables(previous)).map((k) => 'vars.' + k),
    ...Object.keys(fields),
    'previous_messages',
    'event.messages',
    'conversation.prior_runs',
    'step_outputs',
    'steering',
  ]

  function insertVar(key: string) {
    const el = textareaRef.current
    if (!el) return
    const token = `{{ ${key}${command ? ' | shellquote' : ''} }}`
    const start = el.selectionStart
    onChange(el.value.slice(0, start) + token + el.value.slice(el.selectionEnd))
    setPickerOpen(false)
    requestAnimationFrame(() => {
      el.focus()
      el.setSelectionRange(start + token.length, start + token.length)
    })
  }

  return (
    <div className="prompt-wrap">
      <div className="row between">
        <h4>{label}</h4>
        {editing && (
          <button type="button" className="link" onClick={() => setPickerOpen(!pickerOpen)}>
            <Braces />
            Insert variable
          </button>
        )}
      </div>
      {!command && (
        <Select
          label={kind === 'prompt' ? 'Input source' : label + ' source'}
          value={editing ? '@custom' : value}
          options={{ ...options, '@custom': 'Custom template' }}
          onChange={(next) => {
            setCustom(next === '@custom')
            setPickerOpen(false)
            if (next !== '@custom') onChange(next)
          }}
        />
      )}
      {editing && (
        <>
          <textarea
            className="prompt"
            aria-label={
              command ? label : kind === 'prompt' ? 'Input template' : label + ' template'
            }
            placeholder={
              command ? "printf '%s' {{ event.title | shellquote }}" : 'Write a template…'
            }
            ref={textareaRef}
            spellCheck={false}
            rows={kind === 'prompt' ? 5 : 3}
            value={value}
            onChange={(e) => onChange(e.target.value)}
          />
          {pickerOpen && (
            <div className="variable-list">
              {vars.map((v) => (
                <button type="button" key={v} title={fields[v] || v} onClick={() => insertVar(v)}>
                  {earlier[v] ||
                    (v.startsWith('step[')
                      ? conditionFieldName(v, state.source_schemas, previous)
                      : v)}
                </button>
              ))}
            </div>
          )}
        </>
      )}
    </div>
  )
}
