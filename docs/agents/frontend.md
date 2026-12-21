# Frontend Guide

## Layout (`web/src/`)

| Path | Responsibility |
| --- | --- |
| `main.tsx` | App shell, hash navigation, SSE subscription (`workflows_updated`, `events_updated`, `run_updated`, `poll_status`, `step_progress`, `step_activity`), sidebar, polling controls. |
| `types.ts`, `api.ts`, `status.tsx` & `theme.ts` | Backend API types, `fetch` wrapper, single-source-of-truth status grammar (`STATUS_META`, `USER_STATUSES`, `<StatusBadge />`, `settlingSecondsLeft`), workflow encode/decode, step ID helper, model templates, toast emitter (with Undo actions), and `system` / `light` / `dark` theme state. |
| `context/AppContext.tsx` | Shared state, live `progress`, live `transcripts` cache, `Topbar`. |
| `components/ui.tsx` | Design primitives (`Dialog` with sticky header/footer, `MultiSelect` chips, `TagInput`, `Action`, `Select`, `Input`, `NumberBox`, `Toggle`, `Badge`, `Logo`, `Empty`, `Notices`). |
| `components/HarnessPicker.tsx` | Dynamic harness/model/effort selector (`refresh: true` reload, `effort_baked` display, non-blocking warning for uninstalled harnesses). |
| `components/Transcript.tsx` | Live `conclave-reader`-style agent transcript viewer (meta bar, collapsible thoughts, auto-folded tool streaks, colored unified diffs, nested subtools, errors/retries). |
| `workflow/{Editor,Canvas,Inspector,TemplateInput,Mappings,Routes,Preview,Welcome,helpers}.tsx` | Visual workflow studio with parallel groups, selected joins, shared template input, N-way fork canvas (`transform: scale()` zoom), keyboard shortcuts (`Cmd/Ctrl+S`, `Cmd/Ctrl+Z`, `Cmd/Ctrl+Shift+Z`), progressive-disclosure inspector, schema-driven field mappings, visual/Jinja route builder, full workflow dry-run tracer. |
| `pages/{InboxPage,RunsPage,SourcesPage,ModelsPage,EnvironmentPage,SettingsPage}.tsx` | Top-level dashboard screens. `InboxPage` provides hover quick-action buttons with Undo toasts, a 4-button user status switcher in Detail, prior conversation history, and multi-select (long-press, `Ctrl/Cmd+Click`, `Shift+Click`, `Shift+ArrowUp/Down`, `Space`, `Ctrl/Cmd+A`, `Escape`) with a sticky bulk action bar. |
| `styles/{tokens,layout,components,canvas,transcript,responsive}.css` | Semantic CSS-variable light/dark design system (`:root` + `:root[data-theme='dark']`); all responsive breakpoints live in `responsive.css`. |

## UI & State Rules

- **Schema-driven sources**: read `state.source_schemas` for source names, labels, settings forms, field pickers, and preview sample defaults. Never hardcode per-source forms or field dictionaries.
- **Sticky dialogs**: pass modal action buttons through `Dialog`'s `footer` prop so long modals scroll internally while keeping Test/Save buttons visible.
- **Standard CSS transforms**: use `transform: scale()` inside a measured wrapper on the canvas — never use non-standard CSS `zoom`.
- **Stable step IDs**: `goto` routes store `step.id` and display `step.name` via `stepTargetLabel`. Never key route targets on step names.
- **No magic profile keys**: decision model keys are slugified from `label`; never assume a `'default'` profile exists.
- **Progressive disclosure**: default to human-readable controls (e.g., `Full incoming item` input mode, `Yes`/`No` route labels, collapsed Advanced sections) while keeping Jinja templates, raw `config.toml`, and extra harness arguments one click away.

## Build & Test

`web/build.mjs` bundles `web/src/main.tsx` into `src/vigil/static/dashboard.{js,css}` along with Inter font assets. Always rebuild after editing `web/src/`:

```bash
cd web && npm run check
cd web && PLAYWRIGHT_CHANNEL=chrome npm test
```

Playwright launches `tests/browser_fixture.py` (an isolated temporary workspace with fake pollers, fake decision server, and fake Conclave transcripts — no live network calls).
