# Tachikoma Automation Workflow

This document describes the supervised automation workflow for the Tachikoma repository, using the reusable Boundroom harness (formerly `repo-automation`).

## Overview

Tachikoma is a headless Pixel Starships maintenance agent. The automation framework provides a supervisor that runs queued slices sequentially, each slice being a validated unit of work with explicit allowed paths, validation commands, and handoff artifacts.

## Directory Structure

```
tachikoma/
├── AGENTS.md                     # Agent instructions (consumer-owned)
├── Makefile                      # Validation targets (consumer-owned)
├── automation/
│   ├── README.md                 # Framework documentation (synced)
│   ├── boundroom.lock            # Pinned Boundroom commit (consumer-owned)
│   ├── benchmark/                # Effectiveness benchmark (synced, delete_stale)
│   ├── context/                  # Context builder (synced)
│   ├── examples/                 # Example payloads (synced, templates)
│   ├── gauntlet/                 # Critic prompt and review schema (consumer-owned)
│   ├── handoffs/                 # Handoff history (consumer-owned, .gitkeep)
│   ├── ontology/                 # Control-plane model (synced)
│   ├── prompts/                  # Prompt templates (synced, templates)
│   ├── queue/
│   │   └── slices.json           # Work queue (consumer-owned)
│   ├── schemas/                  # Queue/handoff contracts (synced, delete_stale)
│   ├── supervisor/               # Supervisor and run_agent.sh (synced)
│   ├── training/                 # Crew-training benchmark scenarios and baseline (consumer-owned)
│   ├── vocabulary/               # Status and proof vocabulary (synced)
│   └── tests/                    # Harness tests (synced files plus consumer-owned test_adapter.py)
├── docs/
│   └── workflows/
│       └── tachikoma-automation.md   # This file
├── Tools/
│   ├── boundroom-sync.sh         # Sync utility (synced)
│   └── repo-automation-sync.sh   # Old name; forwards to boundroom-sync.sh (synced)
├── run.py                        # Tachikoma entry point
└── sdk/                          # Tachikoma game SDK
```

## Consumer-Owned Files (Not Synced)

These files are created and owned by Tachikoma. They survive resyncs:

- `automation/queue/slices.json` — The work queue
- `automation/handoffs/` — Handoff artifacts (directory with `.gitkeep`)
- `AGENTS.md` — Agent instructions
- `Makefile` — Validation targets
- `.github/workflows/automation-check.yml` — CI workflow
- `docs/workflows/tachikoma-automation.md` — This documentation

## Framework Files (Synced from Boundroom)

`automation/reusable-manifest.json` is the authoritative list of files synced from `raelldottin/boundroom`; `automation/boundroom.lock` pins the commit they came from. Directories the manifest marks `delete_stale` (`automation/benchmark/`, `automation/context/`, `automation/schemas/`, `automation/supervisor/`, `automation/vocabulary/`, `automation/ontology/`) belong to Boundroom: a sync removes any file in them that Boundroom does not ship. Keep Tachikoma-owned files out of them. That is why the crew-training benchmark lives in `automation/training/` and the critic review schema in `automation/gauntlet/`.

## Resyncing the Framework

Run the sync from a Boundroom checkout at the commit to adopt, then commit the synced files together with the updated `automation/boundroom.lock`:

```bash
Tools/boundroom-sync.sh --check --target /path/to/tachikoma --pin <full-sha>
Tools/boundroom-sync.sh --sync --target /path/to/tachikoma --pin <full-sha>
```

See `docs/workflows/boundroom.md` for `--status`, `--omit` and `--force-templates`.

## Prompt Customization

The base prompt at `automation/prompts/base.md` is a template. Tachikoma has customized it with:

- Tachikoma identity ("headless Pixel Starships maintenance agent")
- Safety rules forbidding real credentials, live network calls in tests, premium currency spending
- Preservation of existing gameplay strategy
- README.template → README.md workflow
- Supervisor ownership of queue and handoffs

Consumer prompt overrides survive normal resyncs. Use `--force-templates` to re-baseline from upstream.

## Validation Targets

The `Makefile` provides:

| Target | Runtime | Purpose |
|--------|---------|---------|
| `automation-check` | Python 3.11+ | Run framework harness tests |
| `automation-dry-run` | Python 3.11+ | Supervisor dry run (selects next slice) |
| `syntax-check` | Python 3.11+ | Compile Tachikoma source |
| `test` | Python 3.11+ (checked) | Run Tachikoma unit tests through `scripts/ci.py test` from a temporary directory |
| `test-security` | Python 3.11+ (checked) | Run `tests.test_security` the same way |
| `lint` | Python 3.11+ (checked) | Mirror the CI lint job: pinned ruff, `scripts/ci.py lint`, the format check, advisory `ty` |
| `git-check` | — | Check for whitespace issues |
| `pre-commit` | Python 3.11+ | `lint`, `syntax-check`, `test` and `git-check` |

`PYTHON` defaults to `.venv/bin/python` (absolute) when it exists, else `python3` from `PATH`. `test`,
`test-security` and `lint` stop with a clear message on Python older than 3.11. `make lint` also requires the ruff
version pinned in `.github/requirements-ci.txt`.

## CI Workflow

`.github/workflows/blocking-ci.yml` gates pull requests and the merge queue, and `.github/workflows/postmerge-ci.yml`
reruns the same jobs after each push to main. Both call:

1. `.github/workflows/automation-check.yml` (Python 3.13): `scripts/ci.py repository`, actionlint, the automation
   harness tests, and the lint ratchet with the format check.
2. `.github/workflows/python-tests.yml`: `scripts/ci.py test` on Ubuntu / Python 3.13 for pull requests, and on
   Ubuntu and macOS with Python 3.11 and 3.13 after merge, where Windows runs a portable smoke subset.

**No account secrets are used.** The scheduled account workflows (`.github/workflows/daily-run.yml` and
`.github/workflows/daily-run-langgraph.yml`) remain separate.

## Initial Queue

Two security/auth slices:

1. `security-remove-hardcoded-auth-material` — Remove embedded credentials, add redaction
2. `auth-add-offline-diagnostic-command` — Add `python -m tachikoma doctor --auth` with mocked responses

Policy: `consecutive_autonomous_limit: 2` — supervisor stops after two slices for human review.

## Running the Supervisor Dry Run

```bash
make automation-dry-run
```

Expected output:
- Selected slice: `security-remove-hardcoded-auth-material`
- Handoff path under `automation/handoffs/`
- No queue modification
- No child agent launch
- No network requests
- No GitHub secrets required

## Safety Rules

- Never use real credentials, refresh tokens, device identifiers, or account emails in source, fixtures, handoffs, logs, or tests
- Never contact live Pixel Starships endpoints during automated tests
- Never execute `run.py` with a real authentication string during validation
- Preserve existing training, research, room-upgrade, and resource-spending policy unless the current slice explicitly changes that policy
- Do not spend premium currency or add marketplace purchasing behavior unless the slice explicitly authorizes it and defines a spending limit
- README.md is generated from README.template; documentation changes should update README.template first
- The supervisor owns `automation/queue/slices.json` and `automation/handoffs/`
- Record worthwhile adjacent work in the handoff rather than implementing it