# Flow Deep Review Agent — Implementation Plan

## Context

The team already has `pr-review-agent` doing first-pass PR reviews. But it's single-shot — sends the diff to Claude and hopes for the best. It can't detect cross-file breakage, convention violations, or test gaps because it doesn't explore the repo.

This bot is a **complementary deep reviewer** that covers what pr-review-agent structurally can't. It reads existing review comments before posting to avoid duplication. It uses a multi-agent pipeline (triage → specialists → synthesis) with confidence scoring to reduce noise.

## Key Innovations Over pr-review-agent

- Multi-phase pipeline (cheap model for triage/synthesis, powerful model only for deep analysis)
- Parallel specialist agents with repo access (Read, Grep, Glob)
- Structured output with per-category confidence thresholds
- Dedup against existing review comments
- External versioned prompt templates
- Pydantic-based typed config
- Built-in observability (metrics, cost tracking)

## Tech Stack

| Choice | Value | Rationale |
|--------|-------|-----------|
| SDK | `claude-agent-sdk>=0.1.39` | Active Anthropic package. Gives Claude tool access for repo exploration. |
| Language | Python 3.12+ | Matches team's other bots |
| CLI | Typer | Modern, auto-help, subcommands. New convention (improvement over Click). |
| Config | Pydantic BaseSettings | Typed, validated, loads from `.env`. New convention (improvement over manual JSON). |
| Package mgr | uv + Hatchling | Same as other team bots |
| Linting | ruff + mypy | Same as other team bots |

## Project Structure

```
flow-deep-review-agent/
├── pyproject.toml
├── .python-version               # "3.12"
├── .env.example
├── .gitignore
├── README.md
├── src/flow_deep_review/
│   ├── __init__.py
│   ├── cli.py                    # Typer CLI (review, version commands)
│   ├── config.py                 # Pydantic BaseSettings
│   ├── types.py                  # Finding, TriageResult, PRData, SynthesisResult models
│   │
│   ├── agents/
│   │   └── sdk_client.py         # claude-agent-sdk wrapper (run_agent async fn)
│   │
│   ├── github/
│   │   ├── pr_fetcher.py         # Fetch PR data via `gh api graphql`
│   │   ├── existing_comments.py  # Fetch existing review comments for dedup
│   │   └── comment_poster.py     # Post review with inline comments via `gh api`
│   │
│   ├── pipeline/
│   │   ├── orchestrator.py       # 3-phase pipeline coordinator
│   │   ├── triage.py             # Phase 1: classify files, pick specialists (haiku)
│   │   ├── synthesis.py          # Phase 3: dedup, threshold, format (haiku)
│   │   └── specialists/
│   │       ├── base.py           # BaseSpecialist ABC
│   │       ├── cross_file.py     # Cross-file impact analysis (sonnet + tools)
│   │       ├── security.py       # Security review (sonnet, no tools)
│   │       ├── architecture.py   # Convention enforcement (sonnet + tools)
│   │       ├── test_gaps.py      # Test coverage gaps (sonnet + tools)
│   │       └── dependencies.py   # Dependency analysis (sonnet, no tools)
│   │
│   ├── prompts/
│   │   └── loader.py             # Load & format prompt templates from prompts/ dir
│   │
│   ├── metrics/
│   │   └── collector.py          # ReviewMetrics dataclass, JSON output
│   │
│   └── learnings/
│       └── store.py              # Per-repo learnings (JSON file-based)
│
├── prompts/                      # External markdown prompt templates
│   ├── system_triage.md
│   ├── system_cross_file.md
│   ├── system_security.md
│   ├── system_architecture.md
│   ├── system_test_gaps.md
│   ├── system_dependencies.md
│   ├── system_synthesis.md
│   ├── user_triage.md
│   ├── user_specialist.md
│   ├── user_synthesis.md
│   └── versions/v1.0/            # Snapshot of initial prompts
│
├── tests/
│   ├── conftest.py
│   ├── test_config.py
│   ├── test_types.py
│   ├── test_triage.py
│   ├── test_synthesis.py
│   ├── test_orchestrator.py
│   └── fixtures/
│       ├── sample_pr_data.json
│       └── sample_findings.json
│
├── .github/workflows/deep-review.yml
└── CLAUDE.md
```

## How the Pipeline Works

```
PR Event (CLI or GitHub Action)
        ↓
   Fetch PR data (gh api graphql)
   Fetch existing review comments (gh api)
        ↓
┌──────────────────────────────────────┐
│ PHASE 1: TRIAGE (haiku, no tools)    │
│ Input: PR metadata + diff summary    │
│ Output: TriageResult JSON            │
│   - file classifications by risk     │
│   - which specialists to run         │
│   - files to skip (docs, config)     │
│ Short-circuit if complexity <= 2     │
└──────────────┬───────────────────────┘
               ↓
┌──────────────────────────────────────────────┐
│ PHASE 2: SPECIALISTS (sonnet, parallel)      │
│ Only run specialists recommended by triage   │
│ Each runs via asyncio.gather() concurrently  │
│                                              │
│  cross_file   → Read/Grep/Glob (repo access) │
│  security     → diff only (no tools)         │
│  architecture → Read/Grep/Glob (repo access) │
│  test_gaps    → Read/Grep/Glob (repo access) │
│  dependencies → diff only (no tools)         │
│                                              │
│ Each outputs: list[Finding] with confidence  │
└──────────────┬───────────────────────────────┘
               ↓
┌──────────────────────────────────────┐
│ PHASE 3: SYNTHESIS (haiku, no tools) │
│ 1. Model deduplicates findings       │
│ 2. Model removes already-covered     │
│    (matches against existing comments│
│     from pr-review-agent/humans)     │
│ 3. Python applies confidence         │
│    thresholds per category           │
│ 4. Python sorts by severity          │
│ 5. Python truncates to max_comments  │
│ 6. Model generates summary markdown  │
└──────────────┬───────────────────────┘
               ↓
   Post review via gh api (or --dry-run)
   Emit metrics JSON
```

## Confidence Thresholds (per category, configurable via env)

| Category | Default Threshold | Rationale |
|----------|------------------|-----------|
| security | 70 | Err on side of caution |
| bug | 80 | Standard |
| test-gap | 80 | Standard |
| dependency | 75 | Relatively objective |
| architecture | 85 | Higher bar — subjective |
| performance | 85 | Higher bar — needs evidence |
| style | 95 | Almost never post — pr-review-agent covers this |

## Trigger Modes

1. **CLI** (local dev): `uv run flow-deep-review review owner/repo 123 --dry-run --verbose`
2. **On-demand** (production): Comment `@bot deep-review` on any PR → GitHub Action triggers
3. **Automatic** (production): GitHub Action on `pull_request` events, but only if changedFiles >= 5

## Implementation Order

### Phase A: Foundation
1. `pyproject.toml` — deps, scripts, tooling config
2. `config.py` — Pydantic settings (models, thresholds, GitHub username, log level)
3. `types.py` — Finding, TriageResult, PRData, SynthesisResult, ReviewStats
4. `agents/sdk_client.py` — `run_agent()` async wrapper around claude-agent-sdk
5. `prompts/loader.py` — load markdown templates, format with `{placeholders}`
6. `cli.py` — Typer skeleton with `review` command

### Phase B: Pipeline Core
7. `github/pr_fetcher.py` — GraphQL query via `gh api graphql` (reuse pr-review-agent's query pattern)
8. `github/existing_comments.py` — fetch existing review comments via `gh api`
9. `pipeline/triage.py` — Phase 1 agent (haiku, no tools, JSON output)
10. `pipeline/specialists/base.py` — BaseSpecialist ABC
11. `pipeline/specialists/cross_file.py` — first specialist (the core differentiator)
12. `pipeline/synthesis.py` — Phase 3 (dedup, threshold, format)
13. `pipeline/orchestrator.py` — wire all 3 phases together

### Phase C: Remaining Specialists
14. `pipeline/specialists/security.py`
15. `pipeline/specialists/architecture.py`
16. `pipeline/specialists/test_gaps.py`
17. `pipeline/specialists/dependencies.py`

### Phase D: GitHub Posting & Polish
18. `github/comment_poster.py` — post review via `gh api`
19. `metrics/collector.py` — ReviewMetrics dataclass
20. All prompt `.md` files
21. `.env.example`

### Phase E: CI/CD & Tests
22. `.github/workflows/deep-review.yml`
23. `tests/` — unit tests with fixtures
24. `learnings/store.py` — per-repo learnings (can be added later)

## Key Reference Files

| File | Reuse Pattern |
|------|--------------|
| `flow-cs-bot/src/cs_triage_agent/providers/claude_sdk.py` | claude-agent-sdk imports, ClaudeSDKClient async pattern, error handling |
| `pr-review-agent/src/pr_review_agent/_pr_summary.py` | GraphQL query structure, `gh api graphql` subprocess call |
| `pr-review-agent/src/pr_review_agent/_pr_actions/_action.py` | `asyncio.run()` wrapper, prompt formatting, allowed_tools list |
| `flow-security-agent/src/security_agent/config.py` | Pydantic BaseSettings pattern |
| `flow-cs-bot/prompts/` | External markdown prompt template convention |

## Verification Plan

All commands run from `/Users/appfire-nishthaarora/Documents/code/repos/flow-deep-review-agent`.

1. **Smoke test**: `uv run flow-deep-review review nishtha0921/ai-pr-bot-sandbox 1 --dry-run --verbose` — should print findings to stdout without posting
2. **Live test**: Same without `--dry-run` — should post a review comment on the PR
3. **Unit tests**: `uv run pytest tests/ -v` — mock sdk_client.run_agent, test triage parsing, threshold filtering, dedup logic
4. **Type check**: `uv run mypy src/`
5. **Lint**: `uv run ruff check src/ tests/`
