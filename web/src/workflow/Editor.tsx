import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ArrowDown,
  ArrowUp,
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Ellipsis,
  FlaskConical,
  Pencil,
  Play,
  Plus,
  RotateCcw,
  Save,
  Settings2,
  Split,
  Trash2,
  Workflow as FlowIcon,
  X,
  Zap,
} from 'lucide-react'
import {
  api,
  encodeWorkflow,
  fail,
  makeStepId,
  navigate,
  newStep,
  notify,
  slugify,
  updateConfig,
} from '../api'
import {
  Action,
  Dialog,
  Field,
  IconButton,
  Input,
  Logo,
  NumberBox,
  Select,
  Tile,
  Toggle,
  changeAt,
  moveItem,
} from '../components/ui'
import { Topbar, useApp } from '../context/AppContext'
import type { ItemSummary, Runner, Step, Workflow } from '../types'
import { Canvas } from './Canvas'
import { ConfigureTab } from './Inspector'
import { PreviewTab } from './Preview'
import { RoutesTab } from './Routes'
import { Welcome } from './Welcome'
import { STEP_TYPES, outstandingSteps, triggerSources } from './helpers'

type Tab = 'Configure' | 'Routes' | 'Preview'
type Modal =
  | 'add'
  | 'more'
  | 'settings'
  | 'list'
  | 'test'
  | 'new'
  | 'duplicate'
  | 'delete'
  | 'options'
  | 'discard'

const drafts = new Map<string, Workflow>()
let pendingFocus: { slug: string; index: number | null; tab: Tab } | null = null
window.addEventListener('beforeunload', (event) => {
  if (drafts.size) event.preventDefault()
})

function blankWorkflow(): Workflow {
  return { slug: '', label: '', description: '', cwd: '', max_turns: 12, steps: [] }
}

function uniqueStepName(flow: Workflow, base: string): string {
  let candidate = base
  let n = 2
  while (flow.steps.some((step) => step.name.toLowerCase() === candidate.toLowerCase())) {
    candidate = `${base} ${n++}`
  }
  return candidate
}

export function WorkflowsPage({ id }: { id: string }) {
  const { state } = useApp()
  const library = state.workflows
  if (id !== 'new' && !library.length && !drafts.has('new')) return <Welcome />
  const saved = library.find((w) => w.slug === id) || (id !== 'new' ? library[0] : undefined)
  const key = saved?.slug || 'new'
  return <Workspace key={key} saved={saved} isNew={key === 'new'} />
}

function Workspace({ saved, isNew }: { saved?: Workflow; isNew: boolean }) {
  const { state, refresh } = useApp()
  const key = saved?.slug || 'new'
  const [flow, setFlow] = useState<Workflow>(() => drafts.get(key) ?? saved ?? blankWorkflow())
  const [dirty, setDirty] = useState(drafts.has(key))
  const [modal, setModal] = useState<Modal | null>(isNew && !flow.label ? 'new' : null)
  const initialFocus = pendingFocus && pendingFocus.slug === key ? pendingFocus : null
  if (initialFocus) pendingFocus = null
  const [index, setIndex] = useState<number | null>(
    initialFocus ? initialFocus.index : flow.steps.length ? 0 : -1,
  )
  const [position, setPosition] = useState(0)
  const [addingParallel, setAddingParallel] = useState(false)
  const [tab, setTab] = useState<Tab>(initialFocus ? initialFocus.tab : 'Configure')
  const [openRule, setOpenRule] = useState<number>()
  const [filter, setFilter] = useState('')
  const [history, setHistory] = useState<Workflow[]>([])
  const [future, setFuture] = useState<Workflow[]>([])
  const [newName, setNewName] = useState('')
  const [items, setItems] = useState<ItemSummary[]>([])
  const [eventId, setEventId] = useState('')
  const [templateSlug, setTemplateSlug] = useState('')
  const [problem, setProblem] = useState('')
  const sideRef = useRef<HTMLDivElement>(null)

  const step = index === null || index === -1 ? undefined : flow.steps[index]
  const currentMeta = step ? STEP_TYPES[step.runner] : undefined

  const closeModal = () => {
    setModal(null)
    setAddingParallel(false)
    setProblem('')
    setFilter('')
    if (isNew && !flow.label) navigate('workflows')
  }

  const focusStep = useCallback((i: number, nextTab: Tab = 'Configure', ruleIdx?: number) => {
    setIndex(i)
    setTab(nextTab)
    setOpenRule(ruleIdx)
    sideRef.current?.scrollTo(0, 0)
  }, [])

  useEffect(() => {
    if (!dirty && saved) setFlow(saved)
  }, [saved, dirty])

  useEffect(() => {
    if (modal === 'test') {
      api<{ items: ItemSummary[] }>('events?bucket=all&compact=1&limit=100')
        .then((r) => {
          setItems(r.items)
          setEventId(String(r.items[0]?.id || ''))
        })
        .catch(fail)
    }
  }, [modal])

  const remember = useCallback(
    (nextFlow: Workflow) => {
      drafts.set(key, nextFlow)
      setFlow(nextFlow)
      setDirty(true)
      setProblem('')
    },
    [key],
  )

  const editFlow = useCallback(
    (patch: Partial<Workflow>) => {
      setHistory((h) => [...h.slice(-49), flow])
      setFuture([])
      remember({ ...flow, ...patch })
    },
    [flow, remember],
  )

  const restore = useCallback(
    (nextFlow: Workflow) => {
      remember(nextFlow)
      if (index !== null && index >= nextFlow.steps.length) {
        focusStep(nextFlow.steps.length - 1)
      }
    },
    [focusStep, index, remember],
  )

  const undo = useCallback(() => {
    if (!history.length) return
    setFuture((f) => [flow, ...f])
    setHistory((h) => h.slice(0, -1))
    restore(history[history.length - 1])
  }, [flow, history, restore])

  const redo = useCallback(() => {
    if (!future.length) return
    setHistory((h) => [...h, flow])
    setFuture((f) => f.slice(1))
    restore(future[0])
  }, [flow, future, restore])

  function patchStep(patch: Partial<Step>) {
    if (!step || index === null) return
    editFlow({ steps: changeAt(flow.steps, index, { ...step, ...patch }) })
  }

  function insertStep(at: number, nextStep: Step) {
    const steps = flow.steps.slice()
    steps.splice(at, 0, nextStep)
    editFlow({ steps })
    focusStep(at)
    closeModal()
  }

  const saveWorkflow = useCallback(async () => {
    if (!flow.label.trim() || !flow.steps.length) {
      throw new Error('Name this workflow and add at least one step.')
    }
    if (flow.steps.some((s) => !s.name.trim())) {
      throw new Error('Name every step before saving.')
    }
    if (isNew && state.workflows.some((w) => w.slug === flow.slug)) {
      throw new Error('A workflow with this slug already exists.')
    }
    for (const [i, s] of flow.steps.entries()) {
      if (s.runner === 'decision' && !state.settings.models[s.profile]) {
        focusStep(i)
        throw new Error(`Choose a decision model for ${s.name} before saving.`)
      }
      if (s.join) {
        const ids = flow.steps
          .slice(0, i)
          .filter((other) => other.background)
          .map((other) => other.id)
        if (!ids.length || !s.join.length || s.join.some((id) => id !== '*' && !ids.includes(id))) {
          focusStep(i)
          throw new Error(`Choose earlier background steps for ${s.name}.`)
        }
      }
      if (s.runner === 'shell' && !s.prompt.trim()) {
        focusStep(i)
        throw new Error(`Enter a command for ${s.name}.`)
      }
      if (s.runner === 'send' && (!s.send.host.trim() || !s.prompt.trim())) {
        focusStep(i)
        throw new Error(`Enter a destination and message for ${s.name}.`)
      }
      if (s.runner === 'agent' && !s.harness) {
        focusStep(i)
        throw new Error(`Choose a harness for ${s.name} before saving.`)
      }
      if (
        s.runner === 'decision' &&
        (!s.decisions.length || s.decisions.some((q) => !q.instructions.trim()))
      ) {
        focusStep(i)
        throw new Error(`Add a question and fill in the question text for ${s.name}.`)
      }
      if (s.routes.some((r) => r.action === 'workflow' && !r.target)) {
        focusStep(i, 'Routes')
        throw new Error(`Choose a target workflow for ${s.name}.`)
      }
      if (s.routes.slice(0, -1).some((r) => !r.when || r.when === 'always')) {
        focusStep(i, 'Routes')
        throw new Error(`Move the Always rule to the end of ${s.name} so every rule can run.`)
      }
    }

    const result = await api<{ saved: Workflow; warnings?: string[] }>(
      'workflows',
      encodeWorkflow(flow),
    )
    drafts.delete(key)
    setDirty(false)
    await refresh()
    if (isNew) {
      pendingFocus = { slug: result.saved.slug, index, tab }
      navigate('workflows/' + result.saved.slug)
    }
    if (result.warnings?.length) {
      notify(`Saved with warning: ${result.warnings[0]}`, 'warning')
    } else {
      notify('Workflow saved')
    }
  }, [flow, focusStep, index, isNew, key, refresh, state.settings.models, state.workflows, tab])

  // Keyboard shortcuts: Cmd/Ctrl+S to save, Cmd/Ctrl+Z / Shift+Z for undo/redo
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      const mod = e.metaKey || e.ctrlKey
      if (!mod) return
      const keyLower = e.key.toLowerCase()
      if (keyLower === 's') {
        e.preventDefault()
        if (flow.steps.length) saveWorkflow().catch(fail)
        return
      }
      const target = e.target as HTMLElement | null
      const inEditable =
        target &&
        (target.tagName === 'INPUT' ||
          target.tagName === 'TEXTAREA' ||
          target.isContentEditable)
      if (inEditable) return
      if (keyLower === 'z' && !e.shiftKey) {
        e.preventDefault()
        undo()
      } else if ((keyLower === 'z' && e.shiftKey) || keyLower === 'y') {
        e.preventDefault()
        redo()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [flow.steps.length, redo, saveWorkflow, undo])

  async function runOnInboxItem() {
    const data = await api<{ run: { id: number } }>(`events/${eventId}/runs`, {
      workflow_slug: flow.slug,
    })
    navigate('runs/' + data.run.id)
  }

  function createFlow() {
    const label = newName.trim()
    const slug = slugify(label)
    if (!slug || slug === 'new' || state.workflows.some((w) => w.slug === slug)) {
      setProblem('Choose a unique name containing letters or numbers.')
      return
    }
    const base =
      modal === 'duplicate'
        ? flow
        : (state.workflows.find((w) => w.slug === templateSlug) ?? blankWorkflow())
    const draft: Workflow = {
      ...base,
      label,
      slug,
      steps: base.steps.map((s) => ({ ...s })),
    }
    drafts.set('new', draft)
    setDirty(true)
    setFlow(draft)
    setModal(null)
    setProblem('')
    if (!isNew) navigate('workflows/new')
    else if (!draft.steps.length) {
      setPosition(0)
      setModal('add')
    } else {
      focusStep(0)
    }
  }

  function startNew() {
    setNewName('')
    setTemplateSlug('')
    if (!isNew && drafts.has('new')) navigate('workflows/new')
    else setModal('new')
  }

  const pickWorkflow = (slug: string) => {
    navigate('workflows/' + slug)
    closeModal()
  }

  const optionsStep = flow.steps[position]
  const canParallel =
    optionsStep &&
    ['agent', 'decision', 'shell', 'send'].includes(optionsStep.runner) &&
    !optionsStep.routes.length &&
    !optionsStep.pause_after
  const modalTitles: Record<Modal, string> = {
    add: addingParallel ? 'Add parallel step' : 'Add step',
    more: 'Workflow actions',
    settings: 'Workflow settings',
    list: 'Workflows',
    test: 'Test workflow',
    new: 'New workflow',
    duplicate: 'Duplicate workflow',
    delete: 'Delete workflow?',
    options: optionsStep?.name || 'Step options',
    discard: 'Discard your edits?',
  }

  const defaultModelKey = Object.keys(state.settings.models)[0] || ''
  const defaultShell = state.shells.sh ? 'sh' : Object.keys(state.shells)[0] || 'sh'

  return (
    <>
      <Topbar
        title="Workflows"
        tools={
          <>
            <IconButton title="Workflow actions" icon={Ellipsis} click={() => setModal('more')} />
            <button
              type="button"
              className="test"
              aria-label="Test workflow"
              disabled={!flow.steps.length}
              onClick={() => setModal('test')}
            >
              <Play /> <span>Test workflow</span>
            </button>
            <Action
              className="primary save"
              disabled={!flow.steps.length}
              title="Save workflow (Ctrl/Cmd+S)"
              run={saveWorkflow}
            >
              <Save />
              Save{dirty && <i className="unsaved" />}
            </Action>
          </>
        }
      >
        <ChevronRight className="crumb" size={14} />
        <button
          type="button"
          className="flow-select"
          aria-label="Switch workflow"
          onClick={() => setModal('list')}
        >
          <span className="cut">{flow.label || 'New workflow'}</span>
          <ChevronDown />
        </button>
      </Topbar>

      <div className={'editor ' + (index !== null ? 'has-panel' : '')}>
        <Canvas
          flow={flow}
          index={index}
          select={(i) => focusStep(i)}
          route={(i, r) => focusStep(i, 'Routes', r)}
          add={(i) => {
            setPosition(i)
            setAddingParallel(false)
            setModal('add')
          }}
          addParallel={(i) => {
            setPosition(i)
            setAddingParallel(true)
            setModal('add')
          }}
          more={(i) => {
            setPosition(i)
            setModal('options')
          }}
          undo={history.length ? undo : undefined}
          redo={future.length ? redo : undefined}
        />

        {index !== null && (
          <section className="inspector">
            <header>
              <Tile
                color={currentMeta?.color || 'orange'}
                icon={currentMeta?.icon || Zap}
                small
              />
              <h2>{currentMeta?.title || 'Trigger'}</h2>
              <div className="row tight">
                {step && (
                  <IconButton
                    title="Step options"
                    icon={Ellipsis}
                    click={() => {
                      setPosition(index)
                      setModal('options')
                    }}
                  />
                )}
                <IconButton title="Close panel" icon={X} click={() => setIndex(null)} />
              </div>
            </header>

            {step && (
              <nav className="tabs">
                {(['Configure', 'Routes', 'Preview'] as Tab[]).map((t) => (
                  <button
                    type="button"
                    key={t}
                    className={tab === t ? 'active' : ''}
                    onClick={() => focusStep(index, t)}
                  >
                    {t}
                    {t === 'Routes' && !!step.routes.length && (
                      <span className="count">{step.routes.length}</span>
                    )}
                  </button>
                ))}
              </nav>
            )}

            <div key={index + tab} ref={sideRef} className="panel-scroll">
              {index === -1 ? (
                <TriggerPanel flow={flow} saved={!!saved} />
              ) : (
                step &&
                (tab === 'Configure' ? (
                  <ConfigureTab
                    flow={flow}
                    index={index}
                    change={patchStep}
                    manageModels={() => navigate('models')}
                  />
                ) : tab === 'Routes' ? (
                  <RoutesTab
                    key={openRule}
                    flow={flow}
                    index={index}
                    change={patchStep}
                    open={openRule}
                  />
                ) : (
                  <PreviewTab flow={flow} index={index} />
                ))
              )}
            </div>
          </section>
        )}
      </div>

      {modal && (
        <Dialog title={modalTitles[modal]} close={closeModal}>
          {problem && <div className="alert">{problem}</div>}

          {modal === 'list' && (
            <div className="stack slim">
              <div className="row">
                <Input value={filter} onChange={setFilter} placeholder="Find workflow" autoFocus />
                <button type="button" className="primary" onClick={startNew}>
                  <Plus />
                  New workflow
                </button>
              </div>
              {drafts.has('new') && (
                <button type="button" className="menu-row" onClick={() => pickWorkflow('new')}>
                  {drafts.get('new')!.label} · Draft
                </button>
              )}
              {state.workflows
                .filter((w) =>
                  (w.label + ' ' + w.slug).toLowerCase().includes(filter.toLowerCase()),
                )
                .map((w) => (
                  <button
                    type="button"
                    className="menu-row"
                    key={w.slug}
                    onClick={() => pickWorkflow(w.slug)}
                  >
                    <Tile small icon={FlowIcon} />
                    <span className="cut">
                      {w.label}
                      <small>
                        {w.steps.length} {w.steps.length === 1 ? 'step' : 'steps'} ·{' '}
                        {triggerSources(w, state).length ? 'Automatic' : 'Manual'}
                        {drafts.has(w.slug) ? ' · Unsaved' : ''}
                      </small>
                    </span>
                    {w.slug === flow.slug && <Check />}
                  </button>
                ))}
            </div>
          )}

          {modal === 'more' && (
            <div className="stack tight">
              <button type="button" className="menu-row" onClick={() => setModal('settings')}>
                <Settings2 />
                Workflow settings
              </button>
              {!isNew && (
                <button type="button" className="menu-row" onClick={startNew}>
                  <Plus />
                  New workflow
                </button>
              )}
              <button
                type="button"
                className="menu-row"
                onClick={() => {
                  setNewName(flow.label + ' copy')
                  setModal('duplicate')
                }}
              >
                <Copy />
                Duplicate workflow
              </button>
              <button
                type="button"
                className="menu-row"
                onClick={() => {
                  closeModal()
                  focusStep(-1)
                }}
              >
                <Zap />
                Trigger settings
              </button>
              {dirty && (
                <button
                  type="button"
                  className="menu-row danger"
                  onClick={() => setModal('discard')}
                >
                  <RotateCcw />
                  Discard edits
                </button>
              )}
              {saved && (
                <button
                  type="button"
                  className="menu-row danger"
                  onClick={() => setModal('delete')}
                >
                  <Trash2 />
                  Delete workflow
                </button>
              )}
            </div>
          )}

          {modal === 'discard' && (
            <div className="stack">
              <p>Unsaved edits to this workflow will be lost.</p>
              <Action
                className="danger"
                run={async () => {
                  drafts.delete(key)
                  setDirty(false)
                  setHistory([])
                  setFuture([])
                  setFlow(saved ?? blankWorkflow())
                  focusStep(saved ? 0 : -1)
                  setModal(null)
                  if (!saved) navigate('workflows')
                }}
              >
                Discard edits
              </Action>
            </div>
          )}

          {modal === 'delete' && (
            <div className="stack">
              <p>This removes {flow.label} from your workspace. Past runs stay in history.</p>
              <Action
                className="danger"
                run={async () => {
                  await api('workflows/' + flow.slug, undefined, 'DELETE')
                  drafts.delete(key)
                  await refresh()
                  closeModal()
                  navigate('workflows')
                }}
              >
                Delete workflow
              </Action>
            </div>
          )}

          {(modal === 'new' || modal === 'duplicate') && (
            <div className="stack">
              <Field label="Workflow name">
                <Input
                  value={newName}
                  placeholder="e.g. Review requests"
                  onChange={setNewName}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') createFlow()
                  }}
                  autoFocus
                />
              </Field>
              {modal === 'new' && state.workflows.length > 0 && (
                <Field label="Start from">
                  <Select
                    value={templateSlug}
                    onChange={setTemplateSlug}
                    options={{
                      '': 'Blank workflow',
                      ...Object.fromEntries(state.workflows.map((w) => [w.slug, w.label])),
                    }}
                  />
                </Field>
              )}
              <button
                type="button"
                className="primary"
                disabled={!newName.trim()}
                onClick={createFlow}
              >
                Create workflow
              </button>
            </div>
          )}

          {modal === 'settings' && (
            <div className="stack">
              <Field label="Name">
                <Input value={flow.label} onChange={(label) => editFlow({ label })} />
              </Field>
              <Field label="Description">
                <textarea
                  rows={2}
                  value={flow.description}
                  onChange={(e) => editFlow({ description: e.target.value })}
                />
              </Field>
              <Field label="Default working directory">
                <Input
                  value={flow.cwd}
                  placeholder="Optional path for agent and shell steps"
                  onChange={(cwd) => editFlow({ cwd })}
                />
              </Field>
              <Field
                label="Turn limit"
                hint="Automatic loops pause at this limit. Chained workflow handoffs pause after five transfers."
              >
                <NumberBox
                  value={flow.max_turns}
                  min={1}
                  onChange={(max_turns) => editFlow({ max_turns })}
                />
              </Field>
              <button type="button" className="primary" onClick={closeModal}>
                Done
              </button>
            </div>
          )}

          {modal === 'test' && (
            <div className="stack">
              <p>
                Trace the workflow with sample data. No actions run and no messages leave Vigil.
              </p>
              <button
                type="button"
                onClick={() => {
                  focusStep(Math.max(0, index ?? 0), 'Preview')
                  closeModal()
                }}
              >
                <FlaskConical />
                Open dry-run trace
              </button>
              <hr />
              <h3>Run on an inbox item</h3>
              {items.length ? (
                <>
                  <Select
                    options={Object.fromEntries(items.map((i) => ['e' + i.id, i.title]))}
                    value={'e' + eventId}
                    onChange={(s) => setEventId(s.slice(1))}
                  />
                  <p>
                    {dirty
                      ? 'Save your edits before starting a live run.'
                      : 'Starts a live run. Steps can send messages, execute commands and change files.'}
                  </p>
                  <Action disabled={dirty || !saved} run={runOnInboxItem}>
                    <Play />
                    Run workflow
                  </Action>
                </>
              ) : (
                <p>Dry-run tracing works even when your inbox is empty. Connect a source for live runs.</p>
              )}
            </div>
          )}

          {modal === 'add' && (
            <div className="stack slim">
              {Object.entries(STEP_TYPES)
                .filter(
                  ([runner]) =>
                    !addingParallel || ['agent', 'decision', 'shell', 'send'].includes(runner),
                )
                .map(([runner, meta]) => (
                  <button
                    type="button"
                    className="menu-row"
                    key={runner}
                    onClick={() => {
                      const added = newStep(
                        runner as Runner,
                        uniqueStepName(flow, meta.title),
                        flow.steps.map((s) => s.id),
                        defaultModelKey,
                        flow.steps.slice(0, position).some((s) => !s.background),
                        defaultShell,
                      )
                      if (addingParallel) {
                        added.background = true
                      } else if (
                        runner === 'wait' &&
                        outstandingSteps(flow.steps.slice(0, position)).length
                      ) {
                        added.join = ['*']
                      }
                      insertStep(position, added)
                    }}
                  >
                    <Tile icon={meta.icon} color={meta.color} />
                    <span>
                      {meta.title}
                      <small>{meta.hint}</small>
                    </span>
                    <ChevronRight />
                  </button>
                ))}
            </div>
          )}

          {modal === 'options' && optionsStep && (
            <div className="stack tight">
              <button
                type="button"
                className="menu-row"
                onClick={() => {
                  focusStep(position)
                  closeModal()
                }}
              >
                <Pencil />
                Edit step
              </button>
              <button
                type="button"
                className="menu-row"
                onClick={() => {
                  setPosition(position + 1)
                  setAddingParallel(false)
                  setModal('add')
                }}
              >
                <Plus />
                Insert after
              </button>
              {canParallel && (
                <button
                  type="button"
                  className="menu-row"
                  onClick={() => {
                    if (!optionsStep.background) {
                      editFlow({
                        steps: changeAt(flow.steps, position, {
                          ...optionsStep,
                          background: true,
                        }),
                      })
                    }
                    setPosition(position + 1)
                    setAddingParallel(true)
                    setModal('add')
                  }}
                >
                  <Split />
                  Add parallel step
                </button>
              )}
              <button
                type="button"
                className="menu-row"
                onClick={() =>
                  insertStep(position + 1, {
                    ...optionsStep,
                    id: makeStepId(flow.steps.map((s) => s.id)),
                    name: uniqueStepName(flow, optionsStep.name),
                  })
                }
              >
                <Copy />
                Duplicate
              </button>
              {[-1, 1].map((delta) => (
                <button
                  type="button"
                  className="menu-row"
                  disabled={!flow.steps[position + delta]}
                  key={delta}
                  onClick={() => {
                    editFlow({ steps: moveItem(flow.steps, position, position + delta) })
                    focusStep(position + delta)
                    closeModal()
                  }}
                >
                  {delta === -1 ? <ArrowUp /> : <ArrowDown />}
                  Move {delta === -1 ? 'up' : 'down'}
                </button>
              ))}
              <button
                type="button"
                className="menu-row danger"
                onClick={() => {
                  const removedId = optionsStep.id
                  editFlow({
                    steps: flow.steps
                      .filter((_, i) => i !== position)
                      .map((s) =>
                        s.join && !s.join.includes('*')
                          ? { ...s, join: s.join.filter((id) => id !== removedId) }
                          : s,
                      ),
                  })
                  focusStep(Math.min(position, flow.steps.length - 2))
                  closeModal()
                }}
              >
                <Trash2 />
                Remove step
              </button>
            </div>
          )}
        </Dialog>
      )}
    </>
  )
}

function TriggerPanel({ flow, saved }: { flow: Workflow; saved: boolean }) {
  const { state, refresh } = useApp()
  const { server, sources } = state.settings
  const original = triggerSources(flow, state)
  const [selected, setSelected] = useState(original)

  useEffect(() => {
    setSelected(triggerSources(flow, state))
  }, [flow, state])

  return (
    <div className="stack">
      <h3>New inbox item</h3>
      <p>
        Automatically start this workflow when new items arrive from the checked sources. Leave all
        unchecked to run manually from Inbox.
      </p>
      {state.source_schemas.map((schema) => {
        const checked = selected.includes(schema.name)
        const enabled = Boolean(sources[schema.name]?.enabled)
        return (
          <div key={schema.name} className="stack slim">
            <Toggle
              label={
                <span className="row">
                  <Logo source={schema.name} />
                  {schema.label}
                </span>
              }
              checked={checked}
              change={(on) =>
                setSelected(
                  on ? [...selected, schema.name] : selected.filter((s) => s !== schema.name),
                )
              }
            />
            {!enabled && <small>Disabled in Sources</small>}
            {checked && !original.includes(schema.name) && (
              <small>Replaces the current trigger workflow for {schema.label}.</small>
            )}
          </div>
        )
      })}
      <div className="hint">
        Automatic workflows can send messages and run commands without asking. Add a Wait step
        before acting on untrusted input.
      </div>
      <Action
        disabled={!saved}
        run={async () => {
          const triggers = { ...server.triggers }
          for (const schema of state.source_schemas) {
            const name = schema.name
            if (selected.includes(name) && !original.includes(name)) {
              triggers[name] = flow.slug
            } else if (!selected.includes(name) && original.includes(name)) {
              triggers[name] = ''
            }
          }
          await updateConfig({ 'server.triggers': triggers })
          await refresh()
          notify('Triggers applied')
        }}
      >
        {saved ? 'Apply triggers' : 'Save workflow first'}
      </Action>
      <button type="button" onClick={() => navigate('sources')}>
        Manage sources <ArrowUpRight />
      </button>
    </div>
  )
}
