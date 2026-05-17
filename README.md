# Nocta — Record & Replay Browser Agent

Show an AI agent how to do something once. It watches, understands, and replays it.

## How It Works

1. **Record** — Click Start, do a task in your browser, click Stop
2. **Analyze** — Nocta queries the local capture database (screen frames, UI events, accessibility trees, keystrokes) and uses Claude to understand what you did
3. **Execute** — Claude drives a real browser to replay the action

Each action pattern is saved to gbrain (persistent memory layer) so the agent recalls similar past actions on future runs.

## Data Pipeline

Nocta's recording layer captures three data streams into a local SQLite database:

| Stream | What | How |
|--------|------|-----|
| Frames | Screen captures + accessibility tree + OCR | Periodic snapshots via macOS APIs |
| UI Events | Clicks, keystrokes, clipboard, app switches | OS-level event monitoring |
| Elements | Resolved UI element positions + roles | Accessibility tree parsing |

The analysis engine cross-references all three to reconstruct the user's intent — not just what was on screen, but what they clicked, typed, and were about to do.

### Inference Pipeline

1. Cast wide — query all data sources, no filters
2. Cross-reference frames (ground truth) vs UI events (behavioral trace)
3. Resolve unlabeled clicks via element coordinate matching
4. Decode AZERTY keystrokes (raw key positions → actual characters)
5. Track intent signals (submit, discard, copy-paste sequences)
6. Single Claude call → structured action plan

## Architecture

```
    ┌─────────────┐     ┌──────────────┐     ┌──────────────┐
    │  Browser UI │────▶│  server.py   │────▶│  Claude CLI  │
    │  localhost   │◀────│  (Flask)     │◀────│  (reasoning) │
    └─────────────┘     └──────┬───────┘     └──────────────┘
                               │
                ┌──────────────┼──────────────┐
                │              │              │
         ┌──────┴──────┐ ┌────┴─────┐ ┌──────┴──────┐
         │  Capture DB │ │  gbrain  │ │  Browser    │
         │  (SQLite)   │ │ (memory) │ │  (replay)   │
         └─────────────┘ └──────────┘ └─────────────┘
```

## Quick Start

```bash
git clone <repo>
cd nocta
pip install -r requirements.txt
python server.py
# Open http://localhost:7777
# Demo data included — hit Analyze to see it work
```

## Prerequisites

| Tool | Required for | Install |
|------|-------------|---------|
| Python 3.10+ | Server | — |
| Claude Code CLI | Analyze + Execute | [docs.anthropic.com/claude-code](https://docs.anthropic.com/en/docs/claude-code) |
| gbrain | Persistent memory | `npm i -g gbrain && gbrain init` |
| Screen recorder | Live recording | [github.com/mediar-ai/screenpipe](https://github.com/mediar-ai/screenpipe) |
| agent-browser | Execute (replay) | Bundled with [GStack](https://github.com/anthropics/claude-code) |

Demo mode works with just Python + Claude CLI (sample data included).

## Configuration

Copy `.env.example` to `.env`:

| Variable | Description | Default |
|----------|-------------|---------|
| `CAPTURE_DB` | Path to capture database | Auto-detected |
| `GSTACK_PROFILE` | GStack chromium profile | `~/.gstack/chromium-profile` |
| `PORT` | Server port | `7777` |

## License

MIT
