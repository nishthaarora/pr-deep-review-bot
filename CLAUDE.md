# Flow Deep Review Agent

Multi-agent deep PR reviewer that catches cross-file breakage, security vulnerabilities, convention violations, test gaps, and dependency issues that single-pass reviewers miss.

## Architecture

3-phase pipeline using `claude-agent-sdk`:

```
PR Event → Fetch PR data (gh CLI) → Fetch existing comments
    ↓
Phase 1: TRIAGE (haiku, no tools, 1 turn)
  - Classifies files by risk (high/medium/low/skip)
  - Picks which specialists to run
  - Scores complexity 1-10; short-circuits if <= 2
    ↓
Phase 2: SPECIALISTS (sonnet, parallel via asyncio.gather)
  - cross_file:   Read/Grep/Glob — finds breaking imports/signatures
  - security:     diff-only — injection, auth, secrets, SSRF
  - architecture: Read/Grep/Glob — convention violations
  - test_gaps:    Read/Grep/Glob — missing test coverage
  - dependencies: diff-only — CVEs, version bumps, pinning
    ↓
Phase 3: SYNTHESIS (haiku, no tools)
  1. Model deduplicates against existing PR comments
  2. Python applies per-category confidence thresholds
  3. Python sorts by severity, truncates to max_comments
  4. Model generates markdown summary
    ↓
Post review via gh api (inline comments + summary)
Save metrics + learnings
```

## Key Design Decisions

- **Cheap for triage/synthesis, powerful for analysis**: haiku handles routing and formatting, sonnet does deep analysis with tools.
- **Confidence scoring**: Every finding has a 0-100 score. Per-category thresholds (configurable via env) filter out noise.
- **Dedup against existing comments**: Reads existing PR comments before posting. Uses haiku to match semantically (not just string match).
- **Learnings**: Past findings are stored per-repo in JSON. Specialists receive them as context to avoid re-flagging known issues.
- **External prompt templates**: All prompts live in `prompts/*.md`. Versioned, editable without code changes.

## Project Structure

```
src/flow_deep_review/
├── cli.py                          # Typer CLI entry point
├── config.py                       # Pydantic BaseSettings (DEEP_REVIEW_* env vars)
├── types.py                        # All data models (Finding, PRData, TriageResult, etc.)
├── agents/sdk_client.py            # claude-agent-sdk async wrapper (run_agent)
├── github/
│   ├── pr_fetcher.py               # gh pr view + gh pr diff
│   ├── existing_comments.py        # gh api for existing review/issue comments
│   └── comment_poster.py           # gh api POST review with inline comments
├── pipeline/
│   ├── orchestrator.py             # 3-phase coordinator (entry: run_pipeline)
│   ├── triage.py                   # Phase 1
│   ├── synthesis.py                # Phase 3
│   └── specialists/
│       ├── base.py                 # BaseSpecialist ABC
│       ├── cross_file.py           # Uses tools
│       ├── security.py             # Diff-only
│       ├── architecture.py         # Uses tools
│       ├── test_gaps.py            # Uses tools
│       └── dependencies.py         # Diff-only
├── prompts/loader.py               # Load + format markdown templates
├── metrics/collector.py            # Write ReviewStats to JSON
└── learnings/store.py              # Per-repo learnings (save/load/clear)

prompts/                            # Markdown prompt templates
├── system_triage.md
├── system_cross_file.md
├── system_security.md
├── system_architecture.md
├── system_test_gaps.md
├── system_dependencies.md
├── system_synthesis.md
├── user_triage.md
├── user_specialist.md
└── user_synthesis.md
```

## Development

```bash
# Install
uv sync

# Run (dry run)
uv run flow-deep-review review owner/repo 123 --dry-run --verbose

# Run (posts to PR)
uv run flow-deep-review review owner/repo 123 --verbose

# Tests
uv run python -m pytest tests/ -v

# Lint
uv run ruff check src/ tests/
```

## Configuration

All settings use `DEEP_REVIEW_` env prefix. See `.env.example` for full list.

Key settings:
- `DEEP_REVIEW_SPECIALIST_MODEL`: Model for deep analysis (default: sonnet)
- `DEEP_REVIEW_MAX_COMMENTS`: Max inline comments per review (default: 15)
- `DEEP_REVIEW_SHORT_CIRCUIT_COMPLEXITY`: Skip specialists for trivial PRs (default: 2)
- `DEEP_REVIEW_THRESHOLD_*`: Per-category confidence thresholds (0-100)
- `DEEP_REVIEW_LEARNINGS_DIR`: Where to store per-repo learnings (default: .deep-review/learnings)

## Adding a New Specialist

1. Create `pipeline/specialists/{name}.py` extending `BaseSpecialist`
2. Set `name`, `uses_tools`, implement `analyze()` and `_parse_findings()`
3. Create `prompts/system_{name}.md` with role, responsibilities, confidence scoring, output format
4. Register in `pipeline/orchestrator.py` `SPECIALISTS` dict
5. Add the specialist name to the triage prompt's specialist list (`prompts/system_triage.md`)

## Testing Patterns

- Mock `sdk_client.run_agent` — never call Claude in tests
- Use `conftest.py` fixtures: `sample_pr_data`, `sample_findings`, `sample_triage`
- `reset_settings()` runs automatically between tests (autouse fixture)
- Patch at the module level where `run_agent` is imported, not at `agents.sdk_client`

## GitHub Action Triggers

- **On-demand**: Comment `@bot deep-review` on any PR
- **Automatic**: On PR open/synchronize, if `changedFiles >= DEEP_REVIEW_MIN_CHANGED_FILES`
