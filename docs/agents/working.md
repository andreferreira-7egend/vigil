# Working Principles

## Design Philosophy

- **Grace, not branches**: when a requirement feels awkward to wire in, improve the underlying abstraction instead of stacking `if` branches or special-case flags.
- **One source of truth (DRY)**: define schemas, defaults, enums, and metadata once and derive UI, validation, and serialization from them.
- **Cut, don't accrete**: when replacing a mechanism, delete the old path, schema, and dead UI completely. Keep compatibility aliases only where SQLite rows from an earlier local DB must still load cleanly.
- **Minimal and intuitive**: optimize for a non-technical user opening an empty dashboard first, while exposing power-user controls (Jinja templates, raw TOML, extra harness flags) behind progressive disclosure.
- **Timeless documentation**: docs describe how the system *is*, never how it changed. Do not write migration notes, changelogs, or "previously/now" prose in docs or comments.

## Repository Hygiene

- **User controls git**: do not run `git add`, `git commit`, or `git push` unless explicitly requested.
- **Keep docs synchronized**: when adding a source plugin, step runner, API endpoint, or UI pattern, update the corresponding file under `docs/`.
- **No stray artifacts**: keep scratch files and screenshots outside the repository. Remove temporary build directories (`dist/`) if generated only for packaging checks.

## Verification Boundaries

Always state honestly what was actually verified:

- Run Python lint, format, strict mypy, and unittest suites after backend edits.
- Run `npm run check` (`tsc --noEmit` + `esbuild`) after any `web/` edit so `src/vigil/static/` stays in sync with `web/src/`.
- Run Playwright e2e tests (`PLAYWRIGHT_CHANNEL=chrome npm test`) after UI or API contract changes, and visually inspect live screenshots when changing layout or styling.
- Do not claim live third-party provider verification (GitHub, ADO, Slack, Gemini, Conclave CLIs) unless live credentials were exercised; local fakes verify contracts, not upstream APIs.
