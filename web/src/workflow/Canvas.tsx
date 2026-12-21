import { useEffect, useLayoutEffect, useRef, useState, type PointerEvent } from 'react'
import {
  AlertTriangle,
  ArrowDown,
  ChevronRight,
  CircleSlash,
  CircleStop,
  Ellipsis,
  Maximize,
  Minus,
  Plus,
  Redo2,
  RotateCcw,
  Split,
  Timer,
  Undo2,
  Workflow as FlowIcon,
  Zap,
} from 'lucide-react'
import { formatDuration, sourceLabel } from '../api'
import { harnessName } from '../components/HarnessPicker'
import { IconButton, SourceIcons, Tile } from '../components/ui'
import { useApp } from '../context/AppContext'
import type { Route, Step, Workflow } from '../types'
import {
  EVENT_STATUSES,
  ROUTE_ACTIONS,
  STEP_TYPES,
  ruleLabel,
  stepTargetIndex,
  stepTargetLabel,
  triggerSources,
} from './helpers'

function stepSummary(step: Step, steps: Step[]) {
  switch (step.runner) {
    case 'decision':
      return `Decision · ${step.decisions.length} ${step.decisions.length === 1 ? 'question' : 'questions'}`
    case 'agent':
      return step.harness ? `Agent · ${harnessName(step.harness)}` : 'Choose a harness'
    case 'condition':
      return `Condition · ${step.routes.length} ${step.routes.length === 1 ? 'route' : 'routes'}`
    case 'wait':
      if (step.join) {
        return step.join.includes('*')
          ? 'Wait for all background steps'
          : step.join.length
            ? 'Wait for ' + step.join.map((id) => stepTargetLabel(steps, id)).join(', ')
            : 'Choose background steps'
      }
      return step.seconds > 0
        ? `Wait · ${formatDuration(step.seconds)}${step.refresh_context ? ' · refresh' : ''}`
        : 'Wait for review'
    case 'shell':
      return `${step.shell.shell} · ${step.prompt.split('\n')[0] || 'Enter a command'}`
    case 'send':
      return step.send.host
        ? `To ${step.send.host} · ${step.send.port}`
        : 'Choose a receiving Vigil'
  }
}

function TargetCard({
  route,
  steps,
  stepIndex,
  click,
  compact = false,
}: {
  route: Route
  steps: Step[]
  stepIndex: number
  click: () => void
  compact?: boolean
}) {
  const { state } = useApp()
  const targetIdx = route.action === 'goto' ? stepTargetIndex(steps, route.target) : -1
  const isLoopBack = route.action === 'goto' && targetIdx >= 0 && targetIdx <= stepIndex

  const label =
    route.action === 'exit'
      ? route.event_status === 'ignored'
        ? 'Ignore item'
        : route.event_status
          ? 'Mark as ' + (EVENT_STATUSES[route.event_status] || route.event_status).toLowerCase()
          : 'End workflow'
      : route.action === 'workflow'
        ? state.workflows.find((w) => w.slug === route.target)?.label || route.target || 'Select workflow'
        : route.action === 'goto'
          ? (isLoopBack ? 'Back to ' : 'Jump to ') + (stepTargetLabel(steps, route.target) || 'step')
          : ROUTE_ACTIONS[route.action]

  const Icon = {
    exit: route.event_status === 'ignored' ? CircleSlash : CircleStop,
    pause: Timer,
    workflow: FlowIcon,
    goto: RotateCcw,
    next: ArrowDown,
  }[route.action]

  const color =
    route.action === 'exit' ? 'gray' : route.action === 'pause' ? 'amber' : 'blue'

  return (
    <button
      type="button"
      className={'node target ' + (compact ? 'compact' : '')}
      onClick={click}
    >
      <Tile icon={Icon} small={compact} color={color} />
      <span className="cut">
        {label}
        {!compact && (
          <small>
            {route.action === 'exit'
              ? 'End workflow'
              : isLoopBack
                ? 'Loop back'
                : ROUTE_ACTIONS[route.action]}
          </small>
        )}
      </span>
      <ChevronRight size={15} />
    </button>
  )
}

export function Canvas({
  flow,
  index,
  select,
  route,
  add,
  addParallel,
  more,
  undo,
  redo,
}: {
  flow: Workflow
  index: number | null
  select: (i: number) => void
  route: (i: number, r?: number) => void
  add: (i: number) => void
  addParallel?: (i: number) => void
  more: (i: number) => void
  undo?: () => void
  redo?: () => void
}) {
  const { state } = useApp()
  const triggers = triggerSources(flow, state)
  const [zoom, setZoom] = useState(1)
  const areaRef = useRef<HTMLDivElement>(null)
  const treeRef = useRef<HTMLDivElement>(null)
  const pan = useRef<{ x: number; y: number; left: number; top: number } | null>(null)
  const [viewport, setViewport] = useState({ w: 0, h: 0 })
  const [natural, setNatural] = useState({ w: 360, h: 240 })

  useEffect(() => {
    const el = areaRef.current
    if (!el) return
    const obs = new ResizeObserver(() => setViewport({ w: el.clientWidth, h: el.clientHeight }))
    obs.observe(el)
    return () => obs.disconnect()
  }, [])

  useLayoutEffect(() => {
    const el = treeRef.current
    if (!el) return
    const measure = () => {
      if (el.offsetWidth && el.offsetHeight) {
        setNatural({ w: el.offsetWidth, h: el.offsetHeight })
      }
    }
    measure()
    const obs = new ResizeObserver(measure)
    obs.observe(el)
    return () => obs.disconnect()
  }, [flow])

  const fitBase = viewport.w > 0 ? Math.min(1, Math.max(0.62, (viewport.w - 48) / Math.max(natural.w, 520))) : 1
  const scale = Number((fitBase * zoom).toFixed(3))

  useEffect(() => {
    const el = areaRef.current
    if (!el) return
    el.scrollLeft = Math.max(0, (el.scrollWidth - el.clientWidth) / 2)
  }, [scale, flow.slug])

  useEffect(() => {
    if (index === null) return
    const selectedEl = treeRef.current?.querySelector('.selected')
    const areaEl = areaRef.current
    if (!selectedEl || !areaEl) return
    const r = selectedEl.getBoundingClientRect()
    const a = areaEl.getBoundingClientRect()
    if (r.bottom > a.bottom - 60 || r.top < a.top + 8) {
      selectedEl.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'smooth' })
    }
  }, [index])

  function beginPan(e: PointerEvent<HTMLDivElement>) {
    if (e.pointerType !== 'mouse' || (e.target as HTMLElement).closest('button')) return
    const el = e.currentTarget
    pan.current = { x: e.clientX, y: e.clientY, left: el.scrollLeft, top: el.scrollTop }
    el.setPointerCapture(e.pointerId)
  }

  function plusButton(pos: number) {
    return (
      <div className="connector">
        <button type="button" title="Add step" aria-label="Add step" onClick={() => add(pos)}>
          <Plus />
        </button>
      </div>
    )
  }

  function renderStepNode(step: Step, i: number) {
    const meta = STEP_TYPES[step.runner]
    const missingTool =
      step.runner === 'agent' && step.harness && !state.installed[step.harness]
        ? harnessName(step.harness)
        : step.runner === 'shell' && !state.shells[step.shell.shell]
          ? step.shell.shell
          : ''
    const subtitle = stepSummary(step, flow.steps)

    return (
      <div className={'node selectable ' + (index === i ? 'selected' : '')}>
        <button
          type="button"
          className="node-main"
          onClick={() => select(i)}
          aria-pressed={index === i}
        >
          <Tile icon={meta.icon} color={meta.color} />
          <span className="cut">
            {step.name || meta.title}
            <small title={subtitle}>{subtitle}</small>
          </span>
          {missingTool && (
            <span title={`${missingTool} is not installed`} style={{ color: 'var(--amber-fg)' }}>
              <AlertTriangle size={15} />
            </span>
          )}
        </button>
        <IconButton title={'Options for ' + step.name} icon={Ellipsis} click={() => more(i)} />
      </div>
    )
  }

  function renderChain(i: number, depth = 0): React.ReactNode {
    const step = flow.steps[i]
    if (!step) return null
    if (step.background) {
      let end = i + 1
      while (flow.steps[end]?.background) end++
      const group = flow.steps.slice(i, end)
      const joined = flow.steps[end]?.join
      const waited = joined
        ? joined.includes('*')
          ? group
          : group.filter((s) => joined.includes(s.id))
        : []
      const groupCaption = !flow.steps[end]
        ? group.length > 1
          ? 'Wait for all'
          : 'Wait for completion'
        : waited.length === group.length
          ? 'Wait for all'
          : waited.length > 0
            ? `Wait for ${waited.length} of ${group.length}`
            : 'Continue immediately'
      return (
        <>
          <div className="parallel-group">
            <div className="parallel-head">
              <span className="parallel-heading">
                <Split size={14} />
                {group.length > 1 ? 'Run in parallel' : 'Run in background'}
              </span>
              {addParallel && (
                <button type="button" className="link" onClick={() => addParallel(end)}>
                  <Plus size={13} />
                  Add parallel
                </button>
              )}
            </div>
            <div className="parallel-actions">
              {group.map((s, j) => (
                <div key={s.id}>{renderStepNode(s, i + j)}</div>
              ))}
            </div>
            <small>{groupCaption}</small>
          </div>
          {plusButton(end)}
          {renderChain(end, depth)}
        </>
      )
    }
    const rules = step.routes
    const nextLanes = rules.filter((r) => r.action === 'next').length
    const hasNonNext = rules.some((r) => r.action !== 'next')
    const canFork =
      depth === 0 &&
      rules.length >= 2 &&
      rules.length <= 4 &&
      hasNonNext &&
      ((nextLanes === 1 && i < flow.steps.length - 1) ||
        (nextLanes === 0 && i === flow.steps.length - 1))

    return (
      <>
        {renderStepNode(step, i)}
        {canFork ? (
          <div className="fork">
            <div className="fork-stem" />
            <div className="fork-lanes">
              {rules.map((r, j) => {
                const label = ruleLabel(r, flow.steps.slice(0, i + 1), state.source_schemas)
                const isLoop =
                  r.action === 'goto' &&
                  stepTargetIndex(flow.steps, r.target) >= 0 &&
                  stepTargetIndex(flow.steps, r.target) <= i
                return (
                  <div className="lane" key={j}>
                    <span className="lane-drop" />
                    <button
                      type="button"
                      title={label}
                      className={
                        'branch-name ' +
                        (r.action === 'next' ? 'positive' : isLoop ? 'loop' : '')
                      }
                      onClick={() => route(i, j)}
                    >
                      <i className="dot" />
                      <span className="cut">{label}</span>
                    </button>
                    {r.action === 'next' ? (
                      renderChain(i + 1, depth + 1)
                    ) : (
                      <TargetCard
                        route={r}
                        steps={flow.steps}
                        stepIndex={i}
                        click={() => route(i, j)}
                      />
                    )}
                  </div>
                )
              })}
            </div>
          </div>
        ) : (
          <>
            {rules.length > 0 && (
              <div className={depth > 0 ? 'routes-stack nested' : 'routes-stack'}>
                <button type="button" className="small-button" onClick={() => route(i)}>
                  <Split />
                  {rules.length} {rules.length === 1 ? 'route' : 'routes'}
                </button>
                {rules.map((r, j) => (
                  <div className="branch" key={j}>
                    <button
                      type="button"
                      className="rule"
                      title={r.when}
                      onClick={() => route(i, j)}
                    >
                      {ruleLabel(r, flow.steps.slice(0, i + 1), state.source_schemas)}
                    </button>
                    <TargetCard
                      compact
                      route={r}
                      steps={flow.steps}
                      stepIndex={i}
                      click={() => route(i, j)}
                    />
                  </div>
                ))}
              </div>
            )}
            {step.pause_after && i < flow.steps.length - 1 && (
              <button type="button" className="pause-point" onClick={() => select(i)}>
                <Timer />
                Review before continuing
              </button>
            )}
            {plusButton(i + 1)}
            {renderChain(i + 1, depth)}
          </>
        )}
      </>
    )
  }

  return (
    <div className="canvas">
      <div
        ref={areaRef}
        className="viewport"
        onPointerDown={beginPan}
        onLostPointerCapture={() => {
          pan.current = null
        }}
        onPointerMove={(e) => {
          const p = pan.current
          if (p && areaRef.current) {
            areaRef.current.scrollLeft = p.left + p.x - e.clientX
            areaRef.current.scrollTop = p.top + p.y - e.clientY
          }
        }}
      >
        <div className="scroll-space">
          <div
            className="canvas-stage"
            style={{
              width: Math.max(1, Math.round(natural.w * scale)),
              height: Math.max(1, Math.round(natural.h * scale)),
            }}
          >
            <div
              className="tree"
              ref={treeRef}
              style={{ transform: `scale(${scale})` }}
            >
              <button
                type="button"
                className={'node trigger ' + (index === -1 ? 'selected' : '')}
                onClick={() => select(-1)}
              >
                <Tile icon={Zap} color="orange" />
                <span className="cut">
                  New inbox item
                  <small>
                    {triggers.length === 1
                      ? sourceLabel(state.source_schemas, triggers[0])
                      : triggers.length
                        ? `Trigger · ${triggers.length} sources`
                        : 'Manual trigger'}
                  </small>
                </span>
                {triggers.length ? (
                  <SourceIcons ids={triggers} schemas={state.source_schemas} />
                ) : (
                  <ChevronRight size={16} />
                )}
              </button>
              {plusButton(0)}
              {renderChain(0)}
            </div>
          </div>
        </div>
      </div>

      <div className="canvas-foot">
        <div className="control">
          <IconButton
            title="Zoom out"
            icon={Minus}
            disabled={scale < 0.45}
            click={() => setZoom((z) => Math.max(0.45 / fitBase, z * 0.87))}
          />
          <button type="button" title="Reset zoom" onClick={() => setZoom(1)}>
            {Math.round(scale * 100)}%
          </button>
          <IconButton
            title="Zoom in"
            icon={Plus}
            disabled={zoom >= 1.8}
            click={() => setZoom((z) => Math.min(1.8, z * 1.15))}
          />
          <span className="divider" />
          <IconButton
            title="Fit workflow"
            icon={Maximize}
            click={() => {
              if (!viewport.h || !natural.h) return
              const targetScale = Math.min(
                1,
                (viewport.h - 120) / natural.h,
                (viewport.w - 48) / Math.max(natural.w, 320),
              )
              setZoom(Math.max(0.45, targetScale) / fitBase)
              if (areaRef.current) areaRef.current.scrollTop = 0
            }}
          />
        </div>
        <div className="control">
          <IconButton title="Undo" icon={Undo2} disabled={!undo} click={() => undo?.()} />
          <IconButton title="Redo" icon={Redo2} disabled={!redo} click={() => redo?.()} />
        </div>
        <button
          type="button"
          className="add-step"
          onClick={() => add(flow.steps.length)}
        >
          <Plus />
          Add step
        </button>
      </div>
    </div>
  )
}
