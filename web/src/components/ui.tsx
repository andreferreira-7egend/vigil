import {
  cloneElement,
  isValidElement,
  useEffect,
  useId,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from 'react'
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  Check,
  ChevronDown,
  Copy,
  Inbox,
  Plus,
  Trash2,
  X,
  type LucideIcon,
} from 'lucide-react'
import { fail, notify, pretty, sourceLabel, type NoticeAction } from '../api'
import type { Pairs, SourceSchema, SourceSettingOption } from '../types'

export function Logo({ source, size = 19 }: { source: string; size?: number }) {
  const uid = useId()
  const style = { width: size, height: size, flexShrink: 0 }
  if (source === 'vigil') return <img style={style} src="/static/mark.svg" alt="Vigil" />
  if (source === 'slack')
    return (
      <svg style={style} viewBox="0 0 24 24" aria-label="Slack">
        {['#36C5F0', '#2EB67D', '#ECB22E', '#E01E5A'].map((color, i) => (
          <g key={color} fill={color} transform={'rotate(' + i * 90 + ' 12 12)'}>
            <rect x="1" y="6.3" width="10.35" height="4.95" rx="2.48" />
            <path d="M11.35 5.85H8.9A2.45 2.45 0 1 1 11.35 3.4Z" />
          </g>
        ))}
      </svg>
    )
  if (source === 'github')
    return (
      <svg style={style} viewBox="0 0 24 24" fill="currentColor" aria-label="GitHub">
        <path d="M12 .6A11.65 11.65 0 0 0 8.32 23.3c.59.1.8-.26.8-.57v-2.2c-3.25.71-3.93-1.37-3.93-1.37-.52-1.35-1.29-1.71-1.29-1.71-1.06-.73.08-.72.08-.72 1.17.08 1.78 1.2 1.78 1.2 1.04 1.78 2.72 1.27 3.39.97.1-.76.4-1.27.74-1.57-2.59-.3-5.31-1.29-5.31-5.76 0-1.28.46-2.32 1.2-3.14-.12-.29-.52-1.48.11-3.08 0 0 .99-.32 3.2 1.19a10.94 10.94 0 0 1 5.83 0c2.23-1.51 3.21-1.19 3.21-1.19.64 1.6.24 2.79.12 3.08a4.53 4.53 0 0 1 1.2 3.14c0 4.48-2.73 5.46-5.32 5.76.42.36.79 1.07.79 2.16v3.24c0 .32.21.68.8.56A11.65 11.65 0 0 0 12 .6Z" />
      </svg>
    )
  if (source === 'ado') {
    const gradId = `ado-grad-${uid}`
    return (
      <svg style={style} viewBox="0 0 18 18" aria-label="Azure DevOps">
        <defs>
          <linearGradient
            id={gradId}
            x1="9"
            y1="16.97"
            x2="9"
            y2="1.03"
            gradientUnits="userSpaceOnUse"
          >
            <stop offset="0" stopColor="#0078d4" />
            <stop offset="0.16" stopColor="#1380da" />
            <stop offset="0.53" stopColor="#3c91e5" />
            <stop offset="0.82" stopColor="#559cec" />
            <stop offset="1" stopColor="#5ea0ef" />
          </linearGradient>
        </defs>
        <path
          fill={`url(#${gradId})`}
          d="M17,4v9.74l-4,3.28-6.2-2.26V17L3.29,12.41l10.23.8V4.44Zm-3.41.49L7.85,1V3.29L2.58,4.84,1,6.87v4.61l2.26,1V6.57Z"
        />
      </svg>
    )
  }
  if (source === 'gemini') {
    const gradId = `gem-grad-${uid}`
    return (
      <svg style={style} viewBox="0 0 24 24" aria-label="Gemini">
        <defs>
          <linearGradient id={gradId} x2="0.8" y2="1">
            <stop stopColor="#ea725a" />
            <stop offset=".37" stopColor="#9969e9" />
            <stop offset=".72" stopColor="#4385f6" />
            <stop offset="1" stopColor="#36c8cb" />
          </linearGradient>
        </defs>
        <path
          fill={`url(#${gradId})`}
          d="M12 0C11 7 7 11 0 12c7 1 11 5 12 12 1-7 5-11 12-12C17 11 13 7 12 0"
        />
      </svg>
    )
  }
  return <Inbox size={size} />
}

export function SourceIcons({ ids, schemas }: { ids: string[]; schemas: SourceSchema[] }) {
  return (
    <span className="logos">
      {ids.map((id) => (
        <span key={id} title={sourceLabel(schemas, id)}>
          <Logo source={id} size={16} />
        </span>
      ))}
    </span>
  )
}

export function Tile({
  icon: Icon,
  color = 'accent',
  small = false,
}: {
  icon: LucideIcon
  color?: string
  small?: boolean
}) {
  return (
    <span className={'tile ' + color + (small ? ' small' : '')}>
      <Icon size={small ? 16 : 20} strokeWidth={1.9} />
    </span>
  )
}

export function Badge({ status, label }: { status: string; label?: string }) {
  return <span className={'badge ' + status}>{label ?? pretty(status)}</span>
}

export function Field({
  label,
  hint,
  children,
}: {
  label: ReactNode
  hint?: ReactNode
  children: ReactNode
}) {
  const id = useId()
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      {isValidElement<{ id?: string }>(children) ? cloneElement(children, { id }) : children}
      {hint && <small>{hint}</small>}
    </div>
  )
}

export function Input({
  value,
  onChange,
  placeholder = '',
  type = 'text',
  ...props
}: {
  value?: string | number | null
  onChange: (value: string) => void
  placeholder?: string
  type?: string
} & Omit<React.InputHTMLAttributes<HTMLInputElement>, 'onChange' | 'value'>) {
  return (
    <input
      {...props}
      type={type}
      placeholder={placeholder}
      value={value ?? ''}
      onChange={(e) => onChange(e.target.value)}
    />
  )
}

export function NumberBox({
  id,
  value,
  onChange,
  min = 0,
  max,
  step = 1,
}: {
  id?: string
  value: number
  onChange: (value: number) => void
  min?: number
  max?: number
  step?: number
}) {
  const [draft, setDraft] = useState<string>()
  const bounded = (n: number) =>
    Math.max(min, Math.min(max ?? Infinity, step === 1 ? Math.round(n) : n))
  return (
    <input
      id={id}
      type="number"
      value={draft ?? value}
      min={min}
      max={max}
      step={step}
      onChange={(e) => {
        setDraft(e.target.value)
        const n = e.target.valueAsNumber
        if (Number.isFinite(n) && bounded(n) !== value) onChange(bounded(n))
      }}
      onBlur={() => setDraft(undefined)}
    />
  )
}

export function Select({
  id,
  value,
  onChange,
  options,
  label,
  icon,
}: {
  id?: string
  value?: string | null
  onChange: (value: string) => void
  options: Record<string, string> | string[]
  label?: string
  icon?: ReactNode
}) {
  const entries = Array.isArray(options) ? options.map((s) => [s, s]) : Object.entries(options)
  return (
    <span className={'select' + (icon ? ' has-icon' : '')}>
      {icon}
      <select
        id={id}
        aria-label={label}
        value={value ?? ''}
        onChange={(e) => onChange(e.target.value)}
      >
        {entries.map(([k, v]) => (
          <option key={k} value={k}>
            {v}
          </option>
        ))}
      </select>
      <ChevronDown size={15} />
    </span>
  )
}

export function Toggle({
  label,
  hint,
  checked,
  change,
  disabled = false,
}: {
  label: ReactNode
  hint?: ReactNode
  checked: boolean
  change: (checked: boolean) => void
  disabled?: boolean
}) {
  const control = (
    <label className="toggle">
      <span>{label}</span>
      <input
        type="checkbox"
        role="switch"
        checked={checked}
        onChange={(e) => change(e.target.checked)}
        disabled={disabled}
      />
    </label>
  )
  if (!hint) return control
  return (
    <div className="stack tight">
      {control}
      <small>{hint}</small>
    </div>
  )
}

export function MultiSelect({
  options,
  value,
  onChange,
}: {
  options: SourceSettingOption[]
  value: string[]
  onChange: (next: string[]) => void
}) {
  const selected = new Set(value)
  function toggleOption(optValue: string) {
    if (selected.has(optValue)) {
      onChange(value.filter((v) => v !== optValue))
    } else {
      onChange([...value, optValue])
    }
  }
  return (
    <div className="chips" role="group">
      {options.map((opt) => {
        const active = selected.has(opt.value)
        return (
          <button
            key={opt.value}
            type="button"
            className={'chip' + (active ? ' selected' : '')}
            aria-pressed={active}
            onClick={() => toggleOption(opt.value)}
          >
            {active && <Check size={13} />}
            {opt.label}
          </button>
        )
      })}
    </div>
  )
}

export function TagInput({
  id,
  value,
  onChange,
  placeholder = 'Type and press Enter',
}: {
  id?: string
  value: string[]
  onChange: (next: string[]) => void
  placeholder?: string
}) {
  const [draft, setDraft] = useState('')

  function commit(raw: string) {
    const pieces = raw
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean)
    if (!pieces.length) return
    const next = [...value]
    for (const p of pieces) {
      if (!next.includes(p)) next.push(p)
    }
    onChange(next)
    setDraft('')
  }

  function handleKeyDown(e: KeyboardEvent<HTMLInputElement>) {
    if (e.key === 'Enter' || e.key === ',') {
      e.preventDefault()
      commit(draft)
    } else if (e.key === 'Backspace' && !draft && value.length) {
      onChange(value.slice(0, -1))
    }
  }

  return (
    <div className="tag-box">
      {value.map((tag) => (
        <span className="tag-pill" key={tag}>
          {tag}
          <button
            type="button"
            aria-label={'Remove ' + tag}
            onClick={() => onChange(value.filter((v) => v !== tag))}
          >
            <X size={12} />
          </button>
        </span>
      ))}
      <input
        id={id}
        type="text"
        value={draft}
        placeholder={value.length ? '' : placeholder}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={handleKeyDown}
        onBlur={() => commit(draft)}
      />
    </div>
  )
}

export function IconButton({
  icon: Icon,
  title,
  click,
  disabled,
  className = '',
}: {
  icon: LucideIcon
  title: string
  click: () => void
  disabled?: boolean
  className?: string
}) {
  return (
    <button
      type="button"
      className={'icon ' + className}
      title={title}
      aria-label={title}
      disabled={disabled}
      onClick={click}
    >
      <Icon size={16} />
    </button>
  )
}

export function Dialog({
  title,
  close,
  children,
  footer,
  wide = false,
}: {
  title: string
  close: () => void
  children: ReactNode
  footer?: ReactNode
  wide?: boolean
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current
    if (!dialog) return
    dialog.showModal()
    return () => dialog.close()
  }, [])
  return (
    <dialog
      ref={ref}
      aria-label={title}
      className={wide ? 'wide' : ''}
      onCancel={(e) => {
        e.preventDefault()
        close()
      }}
      onClick={(e) => {
        if (e.target === ref.current) close()
      }}
    >
      <div className="dialog">
        <header className="dialog-head">
          <h2>{title}</h2>
          <IconButton icon={X} title="Close dialog" click={close} />
        </header>
        <div className="dialog-body">{children}</div>
        {footer && <footer className="dialog-foot">{footer}</footer>}
        <Notices />
      </div>
    </dialog>
  )
}

export function Action({
  children,
  run,
  className = 'primary',
  disabled = false,
  title,
}: {
  children: ReactNode
  run: () => Promise<unknown>
  className?: string
  disabled?: boolean
  title?: string
}) {
  const [busy, setBusy] = useState(false)
  return (
    <button
      type="button"
      title={title}
      disabled={busy || disabled}
      className={className}
      onClick={async () => {
        setBusy(true)
        try {
          await run()
        } catch (err) {
          fail(err)
        } finally {
          setBusy(false)
        }
      }}
    >
      {busy ? <span className="loader" /> : children}
    </button>
  )
}

export function Empty({
  icon = Inbox,
  title,
  children,
}: {
  icon?: LucideIcon
  title: string
  children?: ReactNode
}) {
  return (
    <div className="empty">
      <Tile icon={icon} />
      <h3>{title}</h3>
      {children}
    </div>
  )
}

export function OutputBlock({ text }: { text: string }) {
  return (
    <div className="output">
      <pre>{text}</pre>
      <Action
        className="icon"
        title="Copy output"
        run={async () => {
          await navigator.clipboard.writeText(text)
          notify('Copied')
        }}
      >
        <Copy />
      </Action>
    </div>
  )
}

export function changeAt<T>(list: T[], index: number, value: T): T[] {
  return list.map((item, i) => (i === index ? value : item))
}

export function moveItem<T>(list: T[], from: number, to: number): T[] {
  const copy = list.slice()
  const [item] = copy.splice(from, 1)
  copy.splice(to, 0, item)
  return copy
}

export function Order<T>({
  index,
  list,
  change,
}: {
  index: number
  list: T[]
  change: (next: T[]) => void
}) {
  return (
    <div className="row tight">
      <IconButton
        icon={ArrowUp}
        disabled={index === 0}
        title="Move up"
        click={() => change(moveItem(list, index, index - 1))}
      />
      <IconButton
        icon={ArrowDown}
        disabled={index === list.length - 1}
        title="Move down"
        click={() => change(moveItem(list, index, index + 1))}
      />
      <IconButton
        icon={Trash2}
        title="Remove"
        click={() => change(list.filter((_, i) => i !== index))}
      />
    </div>
  )
}

export function KeyValues({
  rows,
  change,
  labels = ['Name', 'Value'],
  add = 'Add field',
}: {
  rows: Pairs
  change: (pairs: Pairs) => void
  labels?: string[]
  add?: string
}) {
  return (
    <div className="stack slim">
      {rows.map(([key, val], i) => (
        <div className="row" key={i}>
          <Input
            aria-label={labels[0]}
            value={key}
            placeholder={labels[0]}
            onChange={(k) => change(changeAt(rows, i, [k, val]))}
          />
          <Input
            aria-label={labels[1]}
            value={val}
            placeholder={labels[1]}
            onChange={(v) => change(changeAt(rows, i, [key, v]))}
          />
          <IconButton
            title="Remove field"
            icon={Trash2}
            click={() => change(rows.filter((_, k) => k !== i))}
          />
        </div>
      ))}
      <button type="button" className="link" onClick={() => change([...rows, ['', '']])}>
        <Plus />
        {add}
      </button>
    </div>
  )
}

export function Notices() {
  const [notice, setNotice] = useState<{
    message: string
    kind: 'ok' | 'error' | 'warning'
    action?: NoticeAction
  }>()
  useEffect(() => {
    let timer: number
    function handle(e: Event) {
      setNotice((e as CustomEvent).detail)
      clearTimeout(timer)
      timer = window.setTimeout(() => setNotice(undefined), 6500)
    }
    window.addEventListener('notice', handle)
    return () => {
      clearTimeout(timer)
      window.removeEventListener('notice', handle)
    }
  }, [])
  if (!notice) return null
  const cls = notice.kind === 'error' ? 'bad' : notice.kind === 'warning' ? 'warn' : ''
  return (
    <div role="status" className={'toast ' + cls}>
      <button
        type="button"
        className="toast-body"
        onClick={() => setNotice(undefined)}
      >
        {notice.kind === 'error' ? (
          <X size={15} />
        ) : notice.kind === 'warning' ? (
          <AlertTriangle size={15} />
        ) : (
          <Check size={15} />
        )}
        <span>{notice.message}</span>
      </button>
      {notice.action && (
        <button
          type="button"
          className="toast-action"
          onClick={() => {
            const act = notice.action
            setNotice(undefined)
            if (act) Promise.resolve(act.run()).catch(fail)
          }}
        >
          {notice.action.label}
        </button>
      )}
    </div>
  )
}
