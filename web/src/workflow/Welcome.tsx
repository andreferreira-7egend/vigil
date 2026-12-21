import { useState } from 'react'
import {
  BookOpen,
  Bot,
  Box,
  Cable,
  ChevronRight,
  CircleCheck,
  Clock3,
  GitFork,
  Plus,
  Workflow,
} from 'lucide-react'
import { navigate } from '../api'
import { Topbar, useApp } from '../context/AppContext'
import { Dialog, Logo, Tile } from '../components/ui'

function HeroDiagram() {
  return (
    <div className="diagram" aria-hidden="true">
      <svg viewBox="0 0 360 172" fill="none">
        <g stroke="var(--diagram-wire)" strokeWidth="1.5">
          <path d="M56 27 H84 C119 27 96 86 137 86 H224 C264 86 241 27 276 27 H304" />
          <path d="M56 145 H84 C119 145 96 86 137 86 H224 C264 86 241 145 276 145 H304" />
          <path d="M26 86 H334" />
        </g>
        <g fill="var(--diagram-node)" stroke="var(--bg-canvas)" strokeWidth="2">
          <circle cx="107" cy="48" r="4.3" />
          <circle cx="254" cy="122" r="4.3" />
          <circle cx="83" cy="86" r="4.3" />
          <circle cx="277" cy="86" r="4.3" />
        </g>
      </svg>
      <div className="tiles left">
        <span>
          <Logo source="github" size={23} />
        </span>
        <span>
          <Logo source="slack" size={24} />
        </span>
        <span>
          <Logo source="ado" size={23} />
        </span>
      </div>
      <div className="central">
        <Workflow size={35} strokeWidth={1.75} />
      </div>
      <div className="tiles right">
        <span>
          <Bot color="var(--accent-text)" />
        </span>
        <span>
          <GitFork color="var(--ink)" />
        </span>
        <span>
          <Clock3 color="var(--muted)" />
        </span>
      </div>
    </div>
  )
}

export function Welcome() {
  const { state } = useApp()
  const [guideOpen, setGuideOpen] = useState(false)
  const connected = Object.values(state.settings.sources).some((src) => Boolean(src?.enabled))
  const listening = state.source_schemas.some(
    (s) => s.push && Boolean(state.settings.sources[s.name]?.enabled) && !state.source_errors[s.name],
  )
  const hasModels = Object.keys(state.settings.models).length > 0

  const checklist = [
    {
      label: 'Connect a source',
      hint: 'Collect messages, mentions, or review requests into your inbox.',
      path: 'sources',
      icon: Cable,
      done: connected,
    },
    {
      label: 'Add a decision model',
      hint: 'Only required for workflows that include a Decision step.',
      path: 'models',
      icon: Box,
      done: hasModels,
    },
    {
      label: 'Create a workflow',
      hint: 'Design steps visually and dry-run trace them before turning on automation.',
      path: 'workflows/new',
      icon: Workflow,
      done: state.workflows.length > 0,
    },
    {
      label: 'Enable polling',
      hint: 'Start scheduled checks for polling sources. Push sources listen as soon as you enable them.',
      path: 'sources',
      icon: Clock3,
      done: state.poller.auto_enabled || listening,
    },
  ]

  return (
    <>
      <Topbar
        title="Workflows"
        tools={
          <button type="button" className="guide" onClick={() => setGuideOpen(true)}>
            <BookOpen />
            Setup guide
          </button>
        }
      />
      <div className="canvas welcome">
        <div className="welcome-body">
          <HeroDiagram />
          <h1>Create your first workflow</h1>
          <p>
            Route incoming items to agents, run commands,
            <br />
            and send results to another Vigil.
          </p>
          <div className="row">
            <button type="button" className="primary" onClick={() => navigate('workflows/new')}>
              <Plus />
              New workflow
            </button>
            <button type="button" onClick={() => navigate('sources')}>
              <Cable />
              {connected ? 'Manage sources' : 'Connect source'}
            </button>
          </div>
        </div>
      </div>
      {guideOpen && (
        <Dialog title="Set up your workspace" close={() => setGuideOpen(false)}>
          <div className="stack slim">
            {checklist.map(({ label, hint, path, icon, done }) => (
              <button
                type="button"
                className="menu-row"
                key={path + label}
                onClick={() => {
                  setGuideOpen(false)
                  navigate(path)
                }}
              >
                <Tile icon={done ? CircleCheck : icon} color={done ? 'teal' : 'accent'} />
                <span className="grow">
                  {label}
                  <small>{hint}</small>
                </span>
                <ChevronRight />
              </button>
            ))}
          </div>
        </Dialog>
      )}
    </>
  )
}
