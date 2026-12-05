# Oncer

Oncer makes AI agents' actions in other systems happen exactly once and report honestly. It records each action's intent in a ledger, derives deterministic action IDs from business keys, checks before acting, resolves unclear outcomes with system-specific probes, coordinates shared resources with leases, and returns only `COMMITTED`, `FAILED` or `UNKNOWN`.

The full spec is in `docs/BUILD_PLAN.md`. Read it before starting any milestone. If this file and the build plan disagree, ask.

## How we work

- Work one milestone at a time, in the order in `docs/BUILD_PLAN.md`.
- For each milestone: propose a plan (files, interfaces, tests) and wait for approval before writing code.
- Keep changes scoped to the current milestone. Don't refactor unrelated code.
- A milestone is done only when lint, format check, type check and tests (see Commands) all pass. Then summarise: what changed, how to run it, open questions.
- If a requirement is ambiguous or conflicts with another, stop and ask. Don't guess.
- Ask before changing the public API, the status machine, the action-ID rules, or the redaction rules.

## Commands

- Install: `uv sync --all-extras`
- Lint and format: `uv run ruff check . && uv run ruff format --check .`
- Type check: `uv run mypy src apps` (strict)
- Test: `uv run pytest` (skips the slow benchmark tests; `uv run pytest --run-slow` runs everything, as CI does)
- Test with Postgres too: `ONCER_TEST_POSTGRES_URL=postgresql://localhost/oncer_test uv run pytest` (Postgres tests are skipped without it; CI always sets it)
- Browser tests need Chromium once: `uv run playwright install chromium` (they're skipped without it)
- Demo (core only, a few seconds each): `uv run oncer demo` (`--naive`, `--check-then-retry`); then `uv run oncer timeline last --demo`
- CLI: `uv run oncer --help` (`list`, `timeline`, `resolve`, `recover`, `shadow-report`, `mcp-proxy`, `demo`, `bench`)
- MCP proxy against the demo CRM: start the CRM, then `uv run --extra mcp oncer mcp-proxy --config examples/mcp_proxy/oncer-mcp.toml` (the demo CRM alone as an MCP server: `uv run --extra mcp python -m apps.demo_crm.mcp_server`). Plain `uv run` drops extras, so keep `--extra mcp`.
- Demo CRM: `uv run python -m apps.demo_crm` (http://127.0.0.1:8100, login demo/demo)
- Benchmark (offline): `uv run oncer bench` (= `uv run python -m apps.bench`; `--browser` drives the UI; needs Chromium)
- Demo GIF: `make demo-gif` (needs VHS, ffmpeg and JetBrains Mono: `brew install vhs ffmpeg && brew install --cask font-jetbrains-mono`; renders docs/demo.gif and docs/demo.mp4 from docs/demo.tape)
- Docs site: `make docs` (`mkdocs build --strict`), preview with `make docs-serve` (http://127.0.0.1:8000)

Keep this list up to date when adding scripts.

## Code style

- Python 3.11+, fully type-hinted, strict type checking. Avoid `Any` unless unavoidable, and then explain why in one line.
- Async-first core with a thin sync wrapper.
- Small, readable functions. Prefer boring, explicit code over clever code; this runs in the write path of real systems.
- Keep `oncer/core` dependency-light (Pydantic only) and free of any agent framework or LLM provider. Everything else goes behind optional extras.
- Names should explain intent, so code needs few comments.
- Validate external input with Pydantic at module boundaries.
- Errors: use specific exception classes (e.g. `IllegalTransitionError`, `PayloadConflictError`). Never swallow exceptions silently.
- Follow Ruff's defaults; don't fight the formatter.

## Comments

- Add comments only where the code can't explain itself: non-obvious decisions, invariants, edge cases, or why something is done a certain way.
- Keep them short and plain: one line where possible.
- Don't comment what the code already says (no `// increment counter`).
- No commented-out code, no TODOs without an issue reference, no decorative banners.
- Public functions and classes get a one-line docstring; add a short example only when usage isn't obvious. Private helpers usually need none.

## Non-negotiables

- Action IDs come only from declared business keys, never from LLM output.
- `UNKNOWN` is never treated as failure. Only a probe or an explicit human resolution moves an action out of it.
- No blind retries. Retry only after a probe returns `not_found`.
- Persist the ledger row before every external call.
- Shadow mode must never change what the wrapped function receives, the caller's result, or the call count.
- Redact secrets and declared sensitive fields before anything is stored, logged or serialised.
- The agent never receives a bare "success" for an unverified action.

## Testing

- Write tests alongside code, not after.
- No real external calls in tests. Use mocks, the bundled `apps/demo_crm`, and sandbox tests behind an env flag (off by default).
- Every branch of the executor and every status transition needs a test. Use Hypothesis property tests for the status machine.
- Bug fixes start with a failing test.

## Security and privacy

- Never commit secrets. Use `.env` (gitignored) and keep `.env.example` updated.
- No real client data anywhere. Use the demo CRM for browser examples.
- Don't log raw payloads.

## Git

- Small, focused commits. Conventional style: `feat(core): ...`, `fix(store): ...`, `test: ...`, `docs: ...`, `chore: ...`.
- One milestone may span several commits; never mix milestones in one commit.

## Project facts

- GitHub: `github.com/oncerhq/oncer`
- PyPI package: `oncer` (import `oncer`; CLI `oncer`; MCP proxy `oncer mcp-proxy`, extra `oncer[mcp]`)
- License: Apache-2.0
- Website: `oncer.dev`
