# Contributing to Memoratum

Thanks for helping make Memoratum better. This guide covers how the project is
developed, tested, and reviewed. For the product overview see [`README.md`](README.md);
for the security model and licensing split see [`docs/SECURITY.md`](docs/SECURITY.md).

## Ground rules

- **Keep changes small and focused.** One logical change per commit. Open an issue
  first for non-trivial features, schema changes, or public API changes so the
  behaviour can be agreed before code is written.
- **Tests come with behaviour.** Bug fixes need a regression test that fails without
  the fix. New features need tests covering the contract, not just the happy path.
  The suite is organised one test module per source module (`tests/test_<module>.py`).
- **Never hardcode machine or deployment specifics.** Use configuration and
  environment variables, temporary directories from the test framework, and paths
  derived at runtime. No literal local directories, data paths, or hardcoded ports
  in code, tests, or scripts.
- **No external telemetry.** Memoratum has no analytics and no tracking. Local audit
  events and usage counters are accounting records stored in SQLite and never leave
  the process. `scripts/check_no_telemetry.py` gates this in CI.
- **Evidence over claims.** Do not commit unverified numbers. Evaluation figures
  must carry a runnable regeneration command, and lexical/offline-stub baselines
  must be labelled as such rather than presented as semantic quality.
- **Keep documentation honest and in sync.** If a PR changes behaviour, defaults,
  configuration, API fields, or limits, update the affected `docs/` page and the
  `README.md` configuration table. Every documented claim should match the code.

## Development setup

Requirements:

- Python ≥ 3.11 and [`uv`](https://docs.astral.sh/uv/)
- Node.js 22+ for the clients and dashboard
- Docker (optional, for container smoke tests)
- SQLite is bundled with Python

```sh
git clone https://github.com/Joey-1123/memoratum
cd memoratum
uv sync --group dev
uv run pytest -q
```

Run the server and background worker alongside each other:

```sh
MEMORATUM_DATA_DIR=./data uv run python -m memoratum
MEMORATUM_DATA_DIR=./data uv run python -m memoratum.worker
```

The default embedder (`hash`) is a deterministic development stub with no token
signal, so retrieval is effectively keyword-only. For offline semantic retrieval
install the optional extra and select `fastembed`:

```sh
uv sync --group dev --extra embeddings
MEMORATUM_EMBEDDINGS_PROVIDER=fastembed uv run python -m memoratum
```

## Checks to run locally

CI runs on Ubuntu and mirrors the list below. Run what is relevant to your change,
and run the full Python suite before opening a PR.

```sh
uv run pytest -q                                      # full Python suite
uv run pytest tests/test_db.py -q                     # focused module (example)
uv run ruff check .                                   # lint
uv run ruff format --check .                          # formatting
uv run python scripts/check_no_telemetry.py           # privacy guard
uv run python scripts/check_coverage_floor.py         # coverage ratchet
uv run python scripts/check_no_new_suppressions.py    # suppression ratchet

npm test --prefix clients/ts                          # TypeScript SDK
node --experimental-strip-types clients/opencode/test.ts
npm ci --prefix dashboard && npm run build --prefix dashboard
```

When changing retrieval, evaluation code, or committed results, also run the
affected evaluation axis and the documentation conformance tests:

```sh
uv run pytest tests/test_eval_docs_conformance.py -q --no-cov
```

A few filesystem, signal, and Docker tests are environment-sensitive on Windows
and macOS. Always confirm failures against CI before assuming they are unrelated
to your change; note any local-only failures in the PR description.

## Commits and pull requests

- Work on a branch from `main`. Do not push direct changes to `main`.
- Use Conventional Commit subjects matching the history, for example
  `fix(search): ...`, `feat(eval): ...`, `test(db): ...`, `docs(contributing): ...`,
  `ci: ...`, `chore: ...`.
- In the PR description, state **what changed**, **why**, and **how it was verified**.
  Include the commands you ran and their observed outcomes. Link related issues with
  `Fixes #N` / `Closes #N` so they close on merge.
- Keep the diff limited to the change. Do not mix unrelated dependency bumps,
  lockfile churn, or formatting cleanups into a functional fix — split them into
  separate PRs.
- All required CI checks must pass before merge. Maintainers merge with a merge
  commit (not squash or rebase) so the per-commit history is preserved.
- Add an entry to [`CHANGELOG.md`](CHANGELOG.md) under `## [Unreleased]` for
  user-visible additions, fixes, and security changes.

## Documentation and licensing

- API changes belong in [`docs/API.md`](docs/API.md); operational changes in
  [`docs/OPERATIONS.md`](docs/OPERATIONS.md); provider changes in
  [`docs/PROVIDERS.md`](docs/PROVIDERS.md).
- Preserve the licence headers and the existing split: `src/memoratum/client.py`
  (Python SDK) and everything under `clients/` are MIT (`LICENSE-MIT`); all other
  server code, dashboard, and docs are AGPL-3.0-or-later (`LICENSE`).
- By contributing, you agree your contribution is licensed under the licence of
  the files you modify.

## AI-assisted contributions — disclosure required

AI coding assistants and agents are welcome as tools, **with disclosure and human
accountability**:

- **Disclose AI use in the PR.** If any code, tests, documentation, lockfiles,
  benchmark output, commit message, or PR/issue description was generated or
  materially assisted by an AI tool/agent/LLM, say so explicitly in the PR
  description. Name the tool or model where known and describe what it contributed
  (for example: "AI tools assisted with implementation, test generation, and this
  description").
- **A human is responsible for every line.** Before submitting, the human author
  must review and understand the changes, run the relevant checks, verify AI claims
  and references, and check for fabricated tests, benchmarks, citations, or
  outputs. Do not open a PR from unreviewed agent output.
- **Do not let AI inflate or hide the diff.** Reject unrelated generated changes
  (extra dependency bumps, lockfiles, formatting, speculative files) and never let
  an AI tool add telemetry, hidden network calls, secrets, or credentials.
- **Be honest in the description.** State plainly what was AI-assisted and what was
  human-verified. If a tool was only used for brainstorming or wording, that still
  counts as assistance — a one-line note is enough, but the disclosure must not be
  omitted.

Example disclosure:

> AI tools assisted with implementation, test generation, and drafting this
> description. I reviewed all changes, ran the commands above locally, and
> confirmed the results against CI.

## Reporting bugs and security issues

- For bugs, include reproduction steps, expected vs actual behaviour, environment
  details (OS, Python/SQLite version, embeddings provider), and relevant logs or
  commands. Use the repository issue labels (`bug`, `documentation`, `enhancement`,
  `good first issue`).
- For security issues, follow [`docs/SECURITY.md`](docs/SECURITY.md). Do not post
  working exploits, live credentials, or real user data in a public issue.
