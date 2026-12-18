import { useEffect, useState } from 'react'
import {
  AlertCircle,
  Brain,
  ChevronRight,
  Layers,
  RefreshCw,
  Terminal,
} from 'lucide-react'
import { api, fail, pretty } from '../api'
import { useApp } from '../context/AppContext'
import type { LiveStep, TranscriptEntry, TranscriptPayload } from '../types'
import { harnessName } from './HarnessPicker'

type ToolEntry = Extract<TranscriptEntry, { kind: 'tool' }>

type Segment =
  | { kind: 'single'; index: number; entry: Exclude<TranscriptEntry, { kind: 'tool' }> }
  | { kind: 'tools'; startIndex: number; tools: ToolEntry[] }

function groupEntries(entries: TranscriptEntry[]): Segment[] {
  const segments: Segment[] = []
  let i = 0
  while (i < entries.length) {
    const entry = entries[i]
    if (entry.kind === 'tool') {
      const startIndex = i
      const tools: ToolEntry[] = []
      while (i < entries.length && entries[i].kind === 'tool') {
        tools.push(entries[i] as ToolEntry)
        i++
      }
      segments.push({ kind: 'tools', startIndex, tools })
    } else {
      segments.push({ kind: 'single', index: i, entry })
      i++
    }
  }
  return segments
}

function summarizeToolCounts(tools: ToolEntry[]): string {
  const counts = new Map<string, number>()
  for (const t of tools) counts.set(t.name, (counts.get(t.name) || 0) + 1)
  return [...counts.entries()].map(([name, n]) => `${name} ×${n}`).join(', ')
}

function formatTokens(n?: number | null): string {
  if (!n) return ''
  if (n >= 1000) return `${(n / 1000).toFixed(n >= 10000 ? 0 : 1)}k`
  return String(n)
}

function ThoughtBlock({ text }: { text: string }) {
  const [open, setOpen] = useState(false)
  const firstLine = text.split('\n').find((line) => line.trim()) || 'Thinking…'
  return (
    <div className="tr-thought">
      <button
        type="button"
        className="tr-thought-head"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
      >
        <Brain size={13} />
        <span className="tr-thought-preview">{firstLine}</span>
        <ChevronRight size={13} className={open ? 'rotate' : ''} />
      </button>
      {open && <div className="tr-thought-body">{text}</div>}
    </div>
  )
}

function ToolRow({ tool }: { tool: ToolEntry }) {
  const [open, setOpen] = useState(false)
  const hasDetails =
    tool.input !== undefined ||
    !!tool.output ||
    !!tool.diff?.length ||
    !!tool.subtools?.length

  return (
    <div className={'tr-tool ' + tool.status}>
      <button
        type="button"
        className="tr-tool-head"
        aria-expanded={open}
        disabled={!hasDetails}
        onClick={() => hasDetails && setOpen(!open)}
      >
        <i className={'dot ' + tool.status} />
        <span className="tr-tool-name">{tool.name}</span>
        <span className="tr-tool-summary" title={tool.summary}>
          {tool.summary || tool.name}
        </span>
        {tool.stat && (tool.stat[0] > 0 || tool.stat[1] > 0) && (
          <span className="tr-stat">
            {tool.stat[0] > 0 && <span className="add">+{tool.stat[0]}</span>}
            {tool.stat[1] > 0 && <span className="del">-{tool.stat[1]}</span>}
          </span>
        )}
        {tool.result_hint && <span className="tr-hint">{tool.result_hint}</span>}
        {hasDetails && <ChevronRight size={13} className={open ? 'rotate' : ''} />}
      </button>
      {open && (
        <div className="tr-tool-body">
          {tool.input !== undefined && tool.input !== null && (
            <pre>
              {typeof tool.input === 'string' ? tool.input : JSON.stringify(tool.input, null, 2)}
            </pre>
          )}
          {!!tool.diff?.length && (
            <div className="tr-diff">
              {tool.diff.map((line, i) => {
                const cls = line.startsWith('@@')
                  ? 'hunk'
                  : line.startsWith('+')
                    ? 'add'
                    : line.startsWith('-')
                      ? 'del'
                      : ''
                return (
                  <div className={'tr-diff-line ' + cls} key={i}>
                    {line}
                  </div>
                )
              })}
            </div>
          )}
          {!!tool.subtools?.length && (
            <div className="tr-subtools">
              {tool.subtools.map((sub, i) => (
                <div key={i}>
                  <b>{sub.name}</b> {sub.summary}
                </div>
              ))}
            </div>
          )}
          {tool.output && <pre>{tool.output}</pre>}
        </div>
      )}
    </div>
  )
}

function ToolGroup({ tools, live }: { tools: ToolEntry[]; live: boolean }) {
  const [expanded, setExpanded] = useState(false)
  const keepVisible = live ? 3 : 2
  const shouldFold = !expanded && tools.length > keepVisible + 1
  const hidden = shouldFold ? tools.slice(0, tools.length - keepVisible) : []
  const shown = shouldFold ? tools.slice(tools.length - keepVisible) : tools

  return (
    <div className="tr-tool-group">
      {shouldFold && (
        <button
          type="button"
          className="tr-fold-bar"
          onClick={() => setExpanded(true)}
        >
          <ChevronRight size={13} />
          <span>
            {hidden.length} earlier {hidden.length === 1 ? 'tool' : 'tools'} ·{' '}
            {summarizeToolCounts(hidden)}
          </span>
        </button>
      )}
      {shown.map((tool, i) => (
        <ToolRow key={i} tool={tool} />
      ))}
    </div>
  )
}

export function Transcript({ runId, step }: { runId: number; step: LiveStep }) {
  const { transcripts, progress } = useApp()
  const key = `${runId}:${step.step_index}`
  const livePayload = transcripts[key]
  const [fetched, setFetched] = useState<TranscriptPayload>()
  const isRunning = step.status === 'running'

  useEffect(() => {
    let active = true
    let timer: number | undefined

    async function load() {
      try {
        const res = await api<TranscriptPayload>(
          `runs/${runId}/steps/${step.step_index}/transcript`,
        )
        if (active) setFetched(res)
      } catch (err) {
        if (active) fail(err)
      }
      if (active && isRunning) {
        timer = window.setTimeout(load, 2500)
      }
    }

    load()
    return () => {
      active = false
      if (timer) clearTimeout(timer)
    }
  }, [runId, step.step_index, isRunning, step.turn_number])

  const data = livePayload ?? fetched
  const meta = data?.meta
  const entries = data?.entries ?? []
  const segments = groupEntries(entries)
  const note = progress[runId]

  const pct =
    meta?.tokens_used && meta?.context_window
      ? Math.round((meta.tokens_used / meta.context_window) * 100)
      : null

  return (
    <div className="transcript">
      <div className="transcript-head">
        <h4>
          <Terminal size={15} />
          Agent transcript
          {isRunning && <i className="dot green" />}
        </h4>
        {isRunning && (
          <span className="badge running">
            {meta?.activity && meta.activity.toLowerCase() !== 'idle' ? meta.activity : 'Running'}
          </span>
        )}
      </div>

      <div className="tr-meta-bar">
        <span>
          <b>{harnessName(meta?.harness || step.harness)}</b>
          {(meta?.model || step.model) && ` · ${meta?.model || step.model}`}
          {(meta?.effort || step.effort) && ` (${pretty(meta?.effort || step.effort)})`}
        </span>
        {meta?.tokens_used ? (
          <span>
            {formatTokens(meta.tokens_used)}
            {meta.context_window ? ` / ${formatTokens(meta.context_window)}` : ''} tokens
            {pct !== null ? ` · ${pct}%` : ''}
          </span>
        ) : null}
        {typeof meta?.cost_usd === 'number' && meta.cost_usd > 0 && (
          <span>${meta.cost_usd.toFixed(3)}</span>
        )}
        {(data?.child || step.conclave_child_id) && (
          <span>{data?.child || step.conclave_child_id}</span>
        )}
      </div>

      <div className="tr-body">
        {isRunning && note?.step_index === step.step_index && note.preview && !entries.length && (
          <p>{note.preview}</p>
        )}
        {!entries.length && (
          <p>
            {isRunning
              ? 'Waiting for agent thoughts, tool calls, or messages…'
              : 'No transcript recorded for this step.'}
          </p>
        )}
        {segments.map((seg, idx) => {
          if (seg.kind === 'tools') {
            return <ToolGroup key={idx} tools={seg.tools} live={isRunning} />
          }
          const e = seg.entry
          if (e.kind === 'thought') {
            return <ThoughtBlock key={idx} text={e.text} />
          }
          if (e.kind === 'message') {
            return (
              <div className="tr-message" key={idx}>
                {e.text}
              </div>
            )
          }
          if (e.kind === 'error') {
            return (
              <div className="tr-error row" key={idx}>
                <AlertCircle size={14} />
                <span>{e.text}</span>
              </div>
            )
          }
          if (e.kind === 'retry') {
            return (
              <div className="tr-retry" key={idx}>
                <RefreshCw size={13} />
                <span>{e.text}</span>
              </div>
            )
          }
          return (
            <div className="tr-compaction" key={idx}>
              <Layers size={13} />
              <span>
                {e.text}
                {e.before_tokens ? ` (${formatTokens(e.before_tokens)} tokens)` : ''}
              </span>
            </div>
          )
        })}
      </div>
    </div>
  )
}
