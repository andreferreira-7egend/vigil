import { useEffect, useState } from 'react'
import { Plus, Trash2 } from 'lucide-react'
import { api } from '../api'
import { IconButton, Input, Logo, Select, changeAt } from '../components/ui'
import { useApp } from '../context/AppContext'
import type { Mapping, SourceSchema } from '../types'
import { COMMON_EVENT_FIELDS } from './helpers'

function SourceFieldPicker({
  schema,
  discoveredKeys,
  value,
  onChange,
}: {
  schema: SourceSchema
  discoveredKeys: string[]
  value: string
  onChange: (next: string) => void
}) {
  const options: Record<string, string> = {
    '': 'Leave blank',
  }
  if (schema.default_message_template) {
    options[schema.default_message_template] = 'Message or description'
  }
  for (const f of schema.fields) {
    if (!Object.hasOwn(options, f.template)) {
      options[f.template] = f.label
    }
  }
  for (const [k, label] of Object.entries(COMMON_EVENT_FIELDS)) {
    const tpl = `{{ ${k} }}`
    if (!Object.hasOwn(options, tpl)) {
      options[tpl] = label
    }
  }
  for (const key of discoveredKeys) {
    const tpl = `{{ event.payload.${key} }}`
    if (!Object.hasOwn(options, tpl)) {
      options[tpl] = `payload.${key}`
    }
  }

  const [editing, setEditing] = useState(false)
  const custom = editing || (!!value && !Object.hasOwn(options, value))

  return (
    <div className="stack slim">
      <div className="row">
        <Logo source={schema.name} size={18} />
        <Select
          label={schema.label + ' field'}
          value={custom ? '@custom' : value}
          onChange={(v) => {
            setEditing(v === '@custom')
            if (v !== '@custom') onChange(v)
          }}
          options={{ ...options, '@custom': 'Custom template' }}
        />
      </div>
      {custom && (
        <textarea
          rows={2}
          aria-label={schema.label + ' template'}
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
      )}
    </div>
  )
}

export function Mappings({
  fields,
  change,
}: {
  fields: Mapping[]
  change: (next: Mapping[]) => void
}) {
  const { state } = useApp()
  const schemas = state.source_schemas
  const [discovered, setDiscovered] = useState<Record<string, string[]>>({})

  useEffect(() => {
    let active = true
    Promise.all(
      schemas.map(async (schema) => {
        try {
          const res = await api<{ discovered_keys: string[] }>(`sources/${schema.name}/fields`)
          return [schema.name, res.discovered_keys || []] as const
        } catch {
          return [schema.name, []] as const
        }
      }),
    ).then((entries) => {
      if (active) setDiscovered(Object.fromEntries(entries))
    })
    return () => {
      active = false
    }
  }, [schemas])

  function addMapping() {
    let name = 'message'
    let i = 1
    while (fields.some(([key]) => key === name)) name = 'message' + ++i
    const defaults = Object.fromEntries(
      schemas.map((s) => [s.name, s.default_message_template || '{{ event.title }}']),
    )
    change([...fields, [name, defaults]])
  }

  return (
    <>
      <h4>Map fields</h4>
      <p>
        Normalize fields from different sources into one shared variable for routes and later steps.
      </p>
      {fields.map(([name, value], i) => {
        const update = (v: Mapping[1]) => change(changeAt(fields, i, [name, v]))
        return (
          <div key={i} className="box stack slim">
            <div className="row">
              <Input
                aria-label="Mapping variable"
                value={name}
                placeholder="Variable name"
                onChange={(nextName) => change(changeAt(fields, i, [nextName, value]))}
              />
              <IconButton
                title="Remove mapping"
                icon={Trash2}
                click={() => change(fields.filter((_, k) => k !== i))}
              />
            </div>

            {typeof value === 'string' ? (
              <>
                <textarea
                  rows={2}
                  value={value}
                  aria-label="Mapping template"
                  onChange={(e) => update(e.target.value)}
                />
                <button
                  type="button"
                  className="link"
                  onClick={() =>
                    update(Object.fromEntries(schemas.map((s) => [s.name, value])))
                  }
                >
                  Choose per source
                </button>
              </>
            ) : (
              <>
                {schemas.map((schema) => (
                  <SourceFieldPicker
                    key={schema.name}
                    schema={schema}
                    discoveredKeys={discovered[schema.name] || []}
                    value={value[schema.name] ?? value['*'] ?? ''}
                    onChange={(v) => update({ ...value, [schema.name]: v })}
                  />
                ))}
                <button
                  type="button"
                  className="link"
                  onClick={() => update(Object.values(value)[0] || '{{ event.title }}')}
                >
                  Use one template for all sources
                </button>
              </>
            )}
            <small>
              Available as <code>{'{{ vars.' + (name || 'field') + ' }}'}</code>
            </small>
          </div>
        )
      })}
      <button type="button" className="dashed" onClick={addMapping}>
        <Plus />
        Add mapping
      </button>
    </>
  )
}
