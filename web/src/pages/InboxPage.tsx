import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent,
  type PointerEvent,
} from 'react'
import {
  ArrowLeft,
  ArrowRight,
  ArrowUpRight,
  Check,
  ChevronRight,
  CircleCheck,
  CircleSlash,
  Clock,
  Eye,
  LoaderCircle,
  MessageSquare,
  Play,
  RefreshCw,
  RotateCcw,
  Search,
  X,
} from 'lucide-react'
import {
  api,
  fail,
  formatDate,
  formatDuration,
  navigate,
  notify,
  sourceLabel,
} from '../api'
import { Action, Badge, Empty, Input, Logo, Select } from '../components/ui'
import { Topbar, useApp } from '../context/AppContext'
import {
  STATUS_META,
  StatusBadge,
  USER_STATUSES,
  isUserStatus,
  settlingSecondsLeft,
} from '../status'
import type { EventStatus, Item, ItemSummary, PriorConversationItem, Run } from '../types'

const PAGE_SIZE = 50
const LONG_PRESS_MS = 400
const LONG_PRESS_DRAG_PX = 8

function useLoad<T>(path: string) {
  const { version } = useApp()
  const [data, setData] = useState<{ path: string; value: T }>()
  useEffect(() => {
    let active = true
    api<T>(path)
      .then((value) => {
        if (active) setData({ path, value })
      })
      .catch(fail)
    return () => {
      active = false
    }
  }, [path, version])
  return data?.path === path ? data.value : null
}

function useNowTicker(active: boolean): number {
  const [nowMs, setNowMs] = useState(() => Date.now())
  useEffect(() => {
    if (!active) return
    setNowMs(Date.now())
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [active])
  return nowMs
}

function ItemDetail({ id }: { id: string }) {
  const { state, refresh } = useApp()
  const data = useLoad<{
    event: Item
    formatted_context: string
    runs: Run[]
    prior_events?: PriorConversationItem[]
  }>('events/' + id)
  const [chosenSlug, setChosenSlug] = useState('')
  const [updatingStatus, setUpdatingStatus] = useState(false)

  const hasFutureReady = Boolean(
    data?.event.status === 'pending' &&
      data.event.ready_at &&
      Date.parse(data.event.ready_at) > Date.now(),
  )
  const nowMs = useNowTicker(hasFutureReady)

  const activeSlug = state.workflows.some((w) => w.slug === chosenSlug)
    ? chosenSlug
    : state.workflows[0]?.slug || ''

  if (!data) return <div className="loader" />
  const { event, runs, prior_events = [] } = data
  const settling = settlingSecondsLeft(event, nowMs)
  const activeRun = runs.find((r) => r.status === 'running' || r.status === 'waiting_review')

  async function updateStatus(nextStatus: EventStatus) {
    if (updatingStatus || event.status === nextStatus) return
    const prevStatus = event.status
    setUpdatingStatus(true)
    try {
      await api(`events/${id}/status`, { status: nextStatus })
      await refresh()
      notify(
        `Marked as ${STATUS_META[nextStatus].label}`,
        'ok',
        isUserStatus(prevStatus)
          ? {
              label: 'Undo',
              run: async () => {
                await api(`events/${id}/status`, { status: prevStatus })
                await refresh()
              },
            }
          : undefined,
      )
    } catch (err) {
      fail(err)
    } finally {
      setUpdatingStatus(false)
    }
  }

  return (
    <div className="stack">
      <div className="row wrap">
        <Logo source={event.source} />
        <b>{sourceLabel(state.source_schemas, event.source)}</b>
        <span>· {event.author || 'Unknown'}</span>
        <StatusBadge status={event.status} settlingSeconds={settling} />
        {(event.message_count ?? 1) > 1 && (
          <span className="count msg-count">
            <MessageSquare size={11} />
            {event.message_count} msgs
          </span>
        )}
      </div>

      <h2>{event.title}</h2>

      <div className="row wrap between">
        <div className="segmented status-switcher" role="group" aria-label="Item status">
          {USER_STATUSES.map((st) => {
            const meta = STATUS_META[st]
            const Icon = meta.icon
            const active = event.status === st
            return (
              <button
                key={st}
                type="button"
                className={active ? 'active ' + st : ''}
                aria-pressed={active}
                disabled={updatingStatus}
                onClick={() => updateStatus(st)}
              >
                <Icon size={14} />
                {meta.label}
              </button>
            )
          })}
        </div>
        {/^https?:\/\//i.test(event.url) && (
          <a className="button" href={event.url} target="_blank" rel="noreferrer">
            Open original <ArrowUpRight />
          </a>
        )}
      </div>

      {settling > 0 && (
        <div className="status-banner settling row between wrap">
          <span className="row">
            <Clock size={15} />
            Waiting {formatDuration(settling)} for follow-up messages before dispatching
          </span>
          <Action
            className="small-action"
            run={async () => {
              await api(`events/${id}/dispatch`, {})
              await refresh()
              notify('Released for dispatch')
            }}
          >
            <Play size={13} />
            Dispatch now
          </Action>
        </div>
      )}

      {event.status === 'in_progress' && activeRun && (
        <div className="status-banner running row between wrap">
          <span className="row">
            <LoaderCircle size={15} className="spin" />
            Workflow run #{activeRun.id} ({activeRun.workflow_label}) is active
          </span>
          <button type="button" className="link" onClick={() => navigate('runs/' + activeRun.id)}>
            View live run <ArrowUpRight />
          </button>
        </div>
      )}

      {event.status === 'failed' && (
        <div className="alert row between wrap">
          <span className="grow">{event.error || 'Workflow run failed.'}</span>
          <Action
            className="small-action"
            run={async () => {
              await api(`events/${id}/status`, { status: 'pending' })
              await refresh()
              notify('Re-queued as Pending')
            }}
          >
            <RotateCcw size={13} />
            Retry
          </Action>
        </div>
      )}

      {event.status !== 'failed' && event.error && <p className="alert">{event.error}</p>}

      <details open>
        <summary>Formatted context</summary>
        <pre>{data.formatted_context}</pre>
      </details>

      {!!prior_events.length && (
        <details>
          <summary>Prior conversation ({prior_events.length})</summary>
          <div className="card">
            {prior_events.map((pe) => (
              <button
                key={pe.id}
                type="button"
                className="line"
                onClick={() => navigate('inbox/' + pe.id)}
              >
                <span className="grow cut">
                  {pe.title}
                  <small>
                    {pe.author || 'Unknown'} · {formatDate(pe.occurred_at)}
                    {pe.latest_run
                      ? ` · ${pe.latest_run.workflow_label} (${pe.latest_run.status})`
                      : ''}
                  </small>
                </span>
                <StatusBadge status={pe.status} />
                <ChevronRight />
              </button>
            ))}
          </div>
        </details>
      )}

      <details>
        <summary>Raw source payload</summary>
        <pre>{JSON.stringify(event.payload, null, 2)}</pre>
      </details>

      <div className="stack slim box">
        <h4>Run a workflow</h4>
        {!state.workflows.length ? (
          <button type="button" onClick={() => navigate('workflows/new')}>
            Create workflow
          </button>
        ) : (
          <>
            <Select
              label="Workflow"
              options={Object.fromEntries(state.workflows.map((w) => [w.slug, w.label]))}
              value={activeSlug}
              onChange={setChosenSlug}
            />
            <div className="row between">
              <button
                type="button"
                disabled={!activeSlug}
                onClick={() => navigate('workflows/' + activeSlug)}
              >
                Edit workflow
              </button>
              <Action
                disabled={!activeSlug}
                run={async () => {
                  const res = await api<{ run: { id: number } }>(`events/${id}/runs`, {
                    workflow_slug: activeSlug,
                  })
                  navigate('runs/' + res.run.id)
                }}
              >
                <Play />
                Run workflow
              </Action>
            </div>
          </>
        )}
      </div>

      {!!runs.length && (
        <div className="stack slim">
          <h4>Runs</h4>
          <div className="card">
            {runs.map((r) => (
              <button
                type="button"
                key={r.id}
                className="line"
                onClick={() => navigate('runs/' + r.id)}
              >
                <span className="grow cut">
                  #{r.id} · {r.workflow_label}
                </span>
                <Badge status={r.status} />
                <ChevronRight />
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}

export function InboxPage({ id }: { id: string }) {
  const { state, refresh } = useApp()
  const [bucket, setBucket] = useState('inbox')
  const [source, setSource] = useState('')
  const [query, setQuery] = useState('')
  const basePath = 'events?' + new URLSearchParams({ bucket, source, q: query }).toString()
  const [cursor, setCursor] = useState({ path: basePath, offset: 0 })
  const offset = cursor.path === basePath ? cursor.offset : 0
  const data = useLoad<{ items: ItemSummary[] }>(
    `${basePath}&compact=1&limit=${PAGE_SIZE + 1}&offset=${offset}`,
  )

  const visibleItems = useMemo(() => (data?.items ?? []).slice(0, PAGE_SIZE), [data])
  const hasAnySettling = useMemo(
    () =>
      visibleItems.some(
        (item) =>
          item.status === 'pending' &&
          item.ready_at &&
          Date.parse(item.ready_at) > Date.now(),
      ),
    [visibleItems],
  )
  const nowMs = useNowTicker(hasAnySettling)

  // Multi-select state
  const [selectedIds, setSelectedIds] = useState<Set<number>>(() => new Set())
  const [anchorId, setAnchorId] = useState<number | null>(null)
  const [focusId, setFocusId] = useState<number | null>(null)
  const [bulkBusy, setBulkBusy] = useState(false)
  const [bulkWorkflow, setBulkWorkflow] = useState('')

  const entriesRef = useRef<HTMLDivElement>(null)
  const suppressClickIdRef = useRef<number | null>(null)
  const longPressRef = useRef<{
    timer: number
    id: number
    x: number
    y: number
    triggered: boolean
  } | null>(null)

  const selectionMode = selectedIds.size > 0
  const activeBulkWorkflow = state.workflows.some((w) => w.slug === bulkWorkflow)
    ? bulkWorkflow
    : state.workflows[0]?.slug || ''

  // Reset selection when switching filter or page
  useEffect(() => {
    setSelectedIds(new Set())
    setAnchorId(null)
    setFocusId(null)
  }, [basePath, offset])

  // Prune any selected IDs that are no longer in the current visible slice
  useEffect(() => {
    const visibleSet = new Set(visibleItems.map((it) => it.id))
    setSelectedIds((prev) => {
      if (!prev.size) return prev
      let changed = false
      const next = new Set<number>()
      for (const itemId of prev) {
        if (visibleSet.has(itemId)) next.add(itemId)
        else changed = true
      }
      return changed ? next : prev
    })
  }, [visibleItems])

  function clearLongPress() {
    if (longPressRef.current) {
      window.clearTimeout(longPressRef.current.timer)
      longPressRef.current = null
    }
  }

  useEffect(() => clearLongPress, [])

  function focusRowElement(itemId: number) {
    const row = entriesRef.current?.querySelector<HTMLElement>(`[data-item-id="${itemId}"]`)
    if (row) {
      row.focus({ preventScroll: false })
      row.scrollIntoView({ block: 'nearest' })
    }
  }

  function toggleOne(itemId: number) {
    setSelectedIds((prev) => {
      const next = new Set(prev)
      if (next.has(itemId)) next.delete(itemId)
      else next.add(itemId)
      return next
    })
    setAnchorId(itemId)
    setFocusId(itemId)
  }

  function selectRange(fromId: number, toId: number) {
    const fromIdx = visibleItems.findIndex((it) => it.id === fromId)
    const toIdx = visibleItems.findIndex((it) => it.id === toId)
    if (fromIdx < 0 || toIdx < 0) {
      setSelectedIds(new Set([toId]))
      setAnchorId(toId)
      setFocusId(toId)
      return
    }
    const start = Math.min(fromIdx, toIdx)
    const end = Math.max(fromIdx, toIdx)
    const next = new Set<number>()
    for (let i = start; i <= end; i++) {
      next.add(visibleItems[i].id)
    }
    setSelectedIds(next)
    setFocusId(toId)
  }

  // Keyboard selection: Shift+ArrowUp/Down, ArrowUp/Down, Space, Ctrl/Cmd+A, Escape
  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if (!visibleItems.length) return
      const target = e.target as HTMLElement | null
      if (
        target &&
        (target.tagName === 'INPUT' ||
          target.tagName === 'TEXTAREA' ||
          target.tagName === 'SELECT' ||
          target.isContentEditable)
      ) {
        return
      }
      if (document.querySelector('dialog[open]')) return

      const insideList = Boolean(entriesRef.current?.contains(target))
      const openItemId = id ? Number(id) : null
      const hasContext =
        selectedIds.size > 0 ||
        insideList ||
        (openItemId !== null && visibleItems.some((it) => it.id === openItemId))

      if (e.key === 'Escape' && selectedIds.size > 0) {
        e.preventDefault()
        setSelectedIds(new Set())
        return
      }

      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a' && (insideList || selectedIds.size > 0)) {
        e.preventDefault()
        setSelectedIds(new Set(visibleItems.map((it) => it.id)))
        if (anchorId === null && visibleItems.length) setAnchorId(visibleItems[0].id)
        if (focusId === null && visibleItems.length) {
          setFocusId(visibleItems[visibleItems.length - 1].id)
        }
        return
      }

      if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && hasContext) {
        const delta = e.key === 'ArrowDown' ? 1 : -1
        const currentId = focusId ?? anchorId ?? openItemId
        const currentIdx =
          currentId !== null ? visibleItems.findIndex((it) => it.id === currentId) : -1

        if (e.shiftKey) {
          e.preventDefault()
          const pivotId =
            anchorId ??
            (currentIdx >= 0 ? visibleItems[currentIdx].id : visibleItems[0].id)
          const baseIdx =
            currentIdx >= 0
              ? currentIdx
              : visibleItems.findIndex((it) => it.id === pivotId)
          const nextIdx = Math.max(0, Math.min(visibleItems.length - 1, baseIdx + delta))
          const nextId = visibleItems[nextIdx].id
          if (anchorId === null) setAnchorId(pivotId)
          selectRange(pivotId, nextId)
          focusRowElement(nextId)
          return
        }

        if (insideList) {
          e.preventDefault()
          const nextIdx =
            currentIdx < 0
              ? delta > 0
                ? 0
                : visibleItems.length - 1
              : Math.max(0, Math.min(visibleItems.length - 1, currentIdx + delta))
          const nextId = visibleItems[nextIdx].id
          setFocusId(nextId)
          focusRowElement(nextId)
        }
        return
      }

      if (e.key === ' ' && insideList) {
        const rowEl = target?.closest<HTMLElement>('[data-item-id]')
        const rowId = rowEl ? Number(rowEl.dataset.itemId) : focusId
        if (rowId && Number.isFinite(rowId)) {
          e.preventDefault()
          toggleOne(rowId)
        }
      }
    }

    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [visibleItems, selectedIds, anchorId, focusId, id])

  function handleRowPointerDown(e: PointerEvent<HTMLDivElement>, itemId: number) {
    if (e.button !== 0) return
    const target = e.target as HTMLElement
    if (target.closest('.row-actions') || target.closest('.entry-check')) return
    if (e.ctrlKey || e.metaKey || e.shiftKey) return

    clearLongPress()
    const stateObj = {
      id: itemId,
      x: e.clientX,
      y: e.clientY,
      triggered: false,
      timer: window.setTimeout(() => {
        if (!longPressRef.current || longPressRef.current.id !== itemId) return
        longPressRef.current.triggered = true
        suppressClickIdRef.current = itemId
        toggleOne(itemId)
        focusRowElement(itemId)
      }, LONG_PRESS_MS),
    }
    longPressRef.current = stateObj
  }

  function handleRowPointerMove(e: PointerEvent<HTMLDivElement>) {
    const lp = longPressRef.current
    if (!lp || lp.triggered) return
    if (Math.hypot(e.clientX - lp.x, e.clientY - lp.y) > LONG_PRESS_DRAG_PX) {
      clearLongPress()
    }
  }

  function handleRowClick(e: MouseEvent<HTMLDivElement>, itemId: number) {
    const target = e.target as HTMLElement
    if (target.closest('.row-actions') || target.closest('.entry-check')) return

    if (suppressClickIdRef.current === itemId) {
      suppressClickIdRef.current = null
      e.preventDefault()
      return
    }

    if (e.shiftKey) {
      e.preventDefault()
      window.getSelection()?.removeAllRanges()
      const pivot =
        anchorId ??
        (id && visibleItems.some((it) => it.id === Number(id)) ? Number(id) : null) ??
        focusId ??
        itemId
      setAnchorId(pivot)
      selectRange(pivot, itemId)
      return
    }

    if (e.ctrlKey || e.metaKey) {
      e.preventDefault()
      toggleOne(itemId)
      return
    }

    if (selectionMode) {
      e.preventDefault()
      toggleOne(itemId)
      return
    }

    setAnchorId(itemId)
    setFocusId(itemId)
    navigate('inbox/' + itemId)
  }

  async function quickSetStatus(item: ItemSummary, nextStatus: EventStatus) {
    const prevStatus = item.status
    try {
      await api(`events/${item.id}/status`, { status: nextStatus })
      await refresh()
      notify(
        `Marked as ${STATUS_META[nextStatus].label}`,
        'ok',
        isUserStatus(prevStatus)
          ? {
              label: 'Undo',
              run: async () => {
                await api(`events/${item.id}/status`, { status: prevStatus })
                await refresh()
              },
            }
          : undefined,
      )
    } catch (err) {
      fail(err)
    }
  }

  async function quickDispatchNow(itemId: number) {
    try {
      await api(`events/${itemId}/dispatch`, {})
      await refresh()
      notify('Released for dispatch')
    } catch (err) {
      fail(err)
    }
  }

  const selectedItems = useMemo(
    () => visibleItems.filter((it) => selectedIds.has(it.id)),
    [visibleItems, selectedIds],
  )
  const selectedHaveSettling = useMemo(
    () => selectedItems.some((it) => settlingSecondsLeft(it, nowMs) > 0),
    [selectedItems, nowMs],
  )
  const allVisibleSelected =
    visibleItems.length > 0 && visibleItems.every((it) => selectedIds.has(it.id))

  async function runBulkStatus(nextStatus: EventStatus) {
    if (!selectedItems.length || bulkBusy) return
    const ids = selectedItems.map((it) => it.id)
    const previousByStatus = new Map<EventStatus, number[]>()
    for (const item of selectedItems) {
      if (isUserStatus(item.status) && item.status !== nextStatus) {
        const list = previousByStatus.get(item.status) ?? []
        list.push(item.id)
        previousByStatus.set(item.status, list)
      }
    }
    setBulkBusy(true)
    try {
      await api('events/batch', { event_ids: ids, action: 'status', status: nextStatus })
      setSelectedIds(new Set())
      await refresh()
      const label = STATUS_META[nextStatus].label
      notify(
        `${ids.length} ${ids.length === 1 ? 'item' : 'items'} marked ${label}`,
        'ok',
        previousByStatus.size > 0
          ? {
              label: 'Undo',
              run: async () => {
                for (const [prevSt, prevIds] of previousByStatus.entries()) {
                  await api('events/batch', {
                    event_ids: prevIds,
                    action: 'status',
                    status: prevSt,
                  })
                }
                await refresh()
              },
            }
          : undefined,
      )
    } catch (err) {
      fail(err)
    } finally {
      setBulkBusy(false)
    }
  }

  async function runBulkDispatch() {
    if (!selectedItems.length || bulkBusy) return
    setBulkBusy(true)
    try {
      const ids = selectedItems.map((it) => it.id)
      await api('events/batch', { event_ids: ids, action: 'dispatch_now' })
      setSelectedIds(new Set())
      await refresh()
      notify(`Dispatched ${ids.length} ${ids.length === 1 ? 'item' : 'items'}`)
    } catch (err) {
      fail(err)
    } finally {
      setBulkBusy(false)
    }
  }

  async function runBulkWorkflow() {
    if (!selectedItems.length || !activeBulkWorkflow || bulkBusy) return
    setBulkBusy(true)
    try {
      const ids = selectedItems.map((it) => it.id)
      const res = await api<{
        started: { event_id: number; run_id: number }[]
        errors: { event_id: number; error: string }[]
      }>('events/batch', {
        event_ids: ids,
        action: 'run',
        workflow_slug: activeBulkWorkflow,
      })
      setSelectedIds(new Set())
      await refresh()
      const wfLabel =
        state.workflows.find((w) => w.slug === activeBulkWorkflow)?.label || activeBulkWorkflow
      if (res.errors.length) {
        notify(
          `Started ${res.started.length} ${wfLabel} run(s); ${res.errors.length} failed`,
          'warning',
        )
      } else {
        notify(
          `Started ${wfLabel} on ${res.started.length} ${res.started.length === 1 ? 'item' : 'items'}`,
        )
      }
    } catch (err) {
      fail(err)
    } finally {
      setBulkBusy(false)
    }
  }

  const anyEnabled = state.source_schemas.some((s) =>
    Boolean(state.settings.sources[s.name]?.enabled),
  )
  const sourceOptions = Object.fromEntries(state.source_schemas.map((s) => [s.name, s.label]))

  return (
    <>
      <Topbar
        title="Inbox"
        tools={
          <Action
            disabled={state.poller.is_polling || !anyEnabled}
            run={async () => {
              await api('poll', {})
              notify('Checking enabled sources')
            }}
          >
            <RefreshCw />
            Poll now
          </Action>
        }
      />

      <div className={'master ' + (id ? 'open-detail' : '')}>
        <section className="collection">
          <div className="filters">
            <div className="search">
              <Search />
              <Input value={query} placeholder="Search items" onChange={setQuery} />
            </div>
            <div className="row">
              <Select
                label="Status filter"
                value={bucket}
                onChange={setBucket}
                options={{
                  inbox: 'Active inbox',
                  all: 'All items',
                  pending: 'Pending',
                  in_progress: 'Running',
                  review: 'Review',
                  failed: 'Failed',
                  done: 'Done',
                  ignored: 'Ignored',
                }}
              />
              <Select
                label="Source filter"
                value={source}
                onChange={setSource}
                options={{ '': 'All sources', ...sourceOptions }}
              />
            </div>
          </div>

          {selectionMode && (
            <div className="bulk-bar" role="toolbar" aria-label="Bulk actions">
              <div className="bulk-group">
                <button
                  type="button"
                  className={'check-box ' + (allVisibleSelected ? 'checked' : '')}
                  title={allVisibleSelected ? 'Deselect all' : 'Select all visible'}
                  aria-label={allVisibleSelected ? 'Deselect all' : 'Select all visible'}
                  onClick={() => {
                    if (allVisibleSelected) setSelectedIds(new Set())
                    else setSelectedIds(new Set(visibleItems.map((it) => it.id)))
                  }}
                >
                  {allVisibleSelected && <Check size={12} strokeWidth={2.5} />}
                </button>
                <span className="bulk-count">{selectedIds.size} selected</span>
                <button
                  type="button"
                  className="icon"
                  title="Clear selection (Esc)"
                  aria-label="Clear selection"
                  onClick={() => setSelectedIds(new Set())}
                >
                  <X size={15} />
                </button>
              </div>

              <div className="bulk-actions">
                <button
                  type="button"
                  className="bulk-btn"
                  disabled={bulkBusy}
                  onClick={() => runBulkStatus('done')}
                >
                  <CircleCheck size={14} />
                  Done
                </button>
                <button
                  type="button"
                  className="bulk-btn"
                  disabled={bulkBusy}
                  onClick={() => runBulkStatus('review')}
                >
                  <Eye size={14} />
                  Review
                </button>
                <button
                  type="button"
                  className="bulk-btn"
                  disabled={bulkBusy}
                  onClick={() => runBulkStatus('ignored')}
                >
                  <CircleSlash size={14} />
                  Ignore
                </button>
                <button
                  type="button"
                  className="bulk-btn"
                  disabled={bulkBusy}
                  onClick={() => runBulkStatus('pending')}
                >
                  <RotateCcw size={14} />
                  Re-queue
                </button>
                {selectedHaveSettling && (
                  <button
                    type="button"
                    className="bulk-btn"
                    disabled={bulkBusy}
                    onClick={() => runBulkDispatch()}
                  >
                    <Play size={14} />
                    Dispatch now
                  </button>
                )}
                {state.workflows.length > 0 && (
                  <div className="bulk-workflow">
                    <Select
                      label="Bulk workflow"
                      value={activeBulkWorkflow}
                      onChange={setBulkWorkflow}
                      options={Object.fromEntries(
                        state.workflows.map((w) => [w.slug, w.label]),
                      )}
                    />
                    <button
                      type="button"
                      className="primary bulk-btn"
                      disabled={bulkBusy || !activeBulkWorkflow}
                      onClick={() => runBulkWorkflow()}
                    >
                      <Play size={13} />
                      Run
                    </button>
                  </div>
                )}
              </div>
            </div>
          )}

          <div
            ref={entriesRef}
            className={'entries ' + (selectionMode ? 'selecting' : '')}
            role="listbox"
            aria-label="Inbox items"
            aria-multiselectable="true"
            key={offset}
          >
            {visibleItems.map((e, idx) => {
              const isSelected = selectedIds.has(e.id)
              const isOpen = String(e.id) === id
              const isDefaultFocus =
                focusId === null &&
                !visibleItems.some((it) => String(it.id) === id) &&
                idx === 0
              const settling = settlingSecondsLeft(e, nowMs)
              return (
                <div
                  key={e.id}
                  data-item-id={e.id}
                  role="option"
                  tabIndex={
                    focusId === e.id || (focusId === null && (isOpen || isDefaultFocus)) ? 0 : -1
                  }
                  aria-selected={isSelected}
                  className={
                    'entry entry-row' +
                    (isOpen ? ' active' : '') +
                    (isSelected ? ' selected' : '')
                  }
                  onPointerDown={(ev) => handleRowPointerDown(ev, e.id)}
                  onPointerMove={handleRowPointerMove}
                  onPointerUp={clearLongPress}
                  onPointerCancel={clearLongPress}
                  onClick={(ev) => handleRowClick(ev, e.id)}
                  onFocus={() => setFocusId(e.id)}
                  onKeyDown={(ev) => {
                    if (ev.key === 'Enter' && ev.target === ev.currentTarget) {
                      ev.preventDefault()
                      if (selectionMode) toggleOne(e.id)
                      else navigate('inbox/' + e.id)
                    }
                  }}
                >
                  <div className="entry-lead">
                    <span className="entry-logo">
                      <Logo source={e.source} />
                    </span>
                    <button
                      type="button"
                      tabIndex={-1}
                      className={'entry-check check-box ' + (isSelected ? 'checked' : '')}
                      aria-label={isSelected ? `Deselect ${e.title}` : `Select ${e.title}`}
                      onClick={(ev) => {
                        ev.stopPropagation()
                        if (ev.shiftKey && anchorId !== null) {
                          selectRange(anchorId, e.id)
                        } else {
                          toggleOne(e.id)
                        }
                      }}
                    >
                      {isSelected && <Check size={12} strokeWidth={2.5} />}
                    </button>
                  </div>

                  <span className="cut">
                    <span className="entry-title">{e.title}</span>
                    <small className="entry-meta">
                      <span>
                        {e.author || 'Unknown'} · {formatDate(e.occurred_at)}
                      </span>
                      {(e.message_count ?? 1) > 1 && (
                        <span className="count msg-count">{e.message_count} msgs</span>
                      )}
                    </small>
                  </span>

                  <div className="entry-tail">
                    <StatusBadge status={e.status} settlingSeconds={settling} />
                    {!selectionMode && (
                      <div className="row-actions" role="group" aria-label="Quick actions">
                        {settling > 0 && (
                          <button
                            type="button"
                            className="icon quick-btn"
                            title="Dispatch now"
                            aria-label="Dispatch now"
                            onClick={(ev) => {
                              ev.stopPropagation()
                              quickDispatchNow(e.id)
                            }}
                          >
                            <Play size={15} />
                          </button>
                        )}
                        {e.status !== 'done' && (
                          <button
                            type="button"
                            className="icon quick-btn done"
                            title="Mark done"
                            aria-label="Mark done"
                            onClick={(ev) => {
                              ev.stopPropagation()
                              quickSetStatus(e, 'done')
                            }}
                          >
                            <CircleCheck size={15} />
                          </button>
                        )}
                        {e.status !== 'review' && (
                          <button
                            type="button"
                            className="icon quick-btn review"
                            title="Mark for review"
                            aria-label="Mark for review"
                            onClick={(ev) => {
                              ev.stopPropagation()
                              quickSetStatus(e, 'review')
                            }}
                          >
                            <Eye size={15} />
                          </button>
                        )}
                        {e.status !== 'ignored' && (
                          <button
                            type="button"
                            className="icon quick-btn ignored"
                            title="Ignore"
                            aria-label="Ignore"
                            onClick={(ev) => {
                              ev.stopPropagation()
                              quickSetStatus(e, 'ignored')
                            }}
                          >
                            <CircleSlash size={15} />
                          </button>
                        )}
                        {(e.status === 'done' ||
                          e.status === 'ignored' ||
                          e.status === 'failed') && (
                          <button
                            type="button"
                            className="icon quick-btn pending"
                            title={e.status === 'failed' ? 'Retry (re-queue)' : 'Re-queue as pending'}
                            aria-label={e.status === 'failed' ? 'Retry' : 'Re-queue'}
                            onClick={(ev) => {
                              ev.stopPropagation()
                              quickSetStatus(e, 'pending')
                            }}
                          >
                            <RotateCcw size={15} />
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                </div>
              )
            })}

            {data && !data.items.length && (
              <Empty
                title={
                  query || source || bucket !== 'inbox'
                    ? 'No matching items'
                    : 'Your inbox is clear'
                }
              >
                <p>
                  {bucket === 'inbox'
                    ? 'Switch to All items to see completed or ignored items, or connect a source.'
                    : 'Items from enabled sources appear here.'}
                </p>
                <div className="row">
                  {bucket === 'inbox' && (
                    <button type="button" onClick={() => setBucket('all')}>
                      Show all items
                    </button>
                  )}
                  <button type="button" onClick={() => navigate('sources')}>
                    Manage sources <ArrowRight />
                  </button>
                </div>
              </Empty>
            )}
          </div>

          {data && (offset > 0 || data.items.length > PAGE_SIZE) && (
            <div className="row pagination">
              <button
                type="button"
                disabled={!offset}
                onClick={() =>
                  setCursor({ path: basePath, offset: Math.max(0, offset - PAGE_SIZE) })
                }
              >
                <ArrowLeft />
                Previous
              </button>
              <small>Page {1 + offset / PAGE_SIZE}</small>
              <button
                type="button"
                disabled={data.items.length <= PAGE_SIZE}
                onClick={() => setCursor({ path: basePath, offset: offset + PAGE_SIZE })}
              >
                Next
                <ArrowRight />
              </button>
            </div>
          )}
        </section>

        {id && (
          <section className="detail">
            <button type="button" className="link" onClick={() => navigate('inbox')}>
              <ArrowLeft />
              Back to inbox
            </button>
            <ItemDetail key={id} id={id} />
          </section>
        )}
      </div>
    </>
  )
}
