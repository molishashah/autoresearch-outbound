# autoresearch-outbound

Autonomous cold outbound copy optimization loop. Ingests campaign performance data + website intent signals, generates new email copy via Claude, deploys to Instantly, and learns from results.

Inspired by Karpathy's [autoresearch](https://x.com/karpathy/status/1886192184808149368) pattern.

## How it works

```
Score → Learn → Generate → Review → Deploy → Log
  ↑                                            |
  └────────────────────────────────────────────┘
```

Each cycle:

1. **Score** — Pull campaign metrics from Instantly + click data from PostHog (UTM-tagged)
2. **Learn** — Extract patterns (winning themes, top pages, intent signals) → `memory/learnings.md`
3. **Generate** — Feed learnings + snapshot + product context to Claude → email variants
4. **Review** — Human approval gate (configurable)
5. **Deploy** — Push approved campaigns to Instantly via API
6. **Log** — Record results to `experiments.jsonl` and `results.tsv`

## Stack

- **Instantly** — Campaign creation, email sending, reply tracking
- **PostHog** — Click tracking via UTM tags, visitor journey analysis
- **Claude (Anthropic)** — Copy generation with performance context
- **Python 3.11+**

## Setup

```bash
pip install -e .
```

Create a `.env` file:

```
INSTANTLY_API_KEY=...
POSTHOG_API_KEY=...
POSTHOG_PROJECT_ID=...
POSTHOG_HOST=https://us.posthog.com
ANTHROPIC_API_KEY=...
```

## Usage

```bash
# Take a snapshot of current performance
python snapshot.py

# Run a full cycle (dry run)
python experiment.py --dry-run

# Run scoring only
python experiment.py --score-only

# Generate copy without deploying
python experiment.py --generate-only

# Full cycle with deployment
python experiment.py
```

## File structure

```
├── clients.py          # Instantly + PostHog API wrappers
├── copywriter.py       # Claude prompt + copy generation
├── experiment.py       # Main loop orchestration
├── metrics.py          # Scoring (composite: 0.6×CTR + 0.4×reply rate)
├── snapshot.py         # Compresses campaign state into LLM-sized JSON
├── config.yaml         # Weights, thresholds, reference campaigns
├── offers.json         # This week's content offers to promote
├── product.md          # Product context (grounding doc for Claude)
├── results.tsv         # Cycle-over-cycle results log
├── memory/
│   ├── learnings.md    # Accumulated patterns (fed to Claude each cycle)
│   ├── experiments.jsonl  # Experiment metadata
│   └── snapshots/      # Historical snapshots
└── data/
    ├── snapshot.json    # Latest compressed state (gitignored)
    └── draft_proposal.json  # Most recent generated draft
```

## Configuration

`config.yaml` controls:

- **Reference campaigns** — Existing campaigns the system learns from (never modified)
- **Metrics** — `composite_score = 0.6 × click_rate + 0.4 × reply_rate`
- **Thresholds** — Winner (≥20% lift), loser (≥20% decline), min 50 sends before scoring
- **Constraints** — 3 variants per step, 4 steps per sequence
- **Review gate** — `true` = require human approval before deploying

## Environment variables

Beyond API keys, the loop reads:

- `COMPANY_DOMAIN` — your website domain (e.g. `example.com`), used to categorize clicked pages
- `COMPANY_SITE_URL` — full site URL (e.g. `https://www.example.com`), used to shorten page URLs in learnings
- `INTERNAL_TRAFFIC_FILTERS` — comma-separated substrings (e.g. your company domain, teammate emails) excluded from click data
