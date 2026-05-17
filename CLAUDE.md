# Nocta — Record & Replay Browser Agent

Record a browser action, understand it with Claude, replay it autonomously.

## Architecture

- server.py — Flask orchestrator (localhost:7777)
- skills/ — analysis + execution prompt templates, loaded by server.py
- gbrain — persistent action memory
- Capture DB — local SQLite with frames, ui_events, elements
- agent-browser — Chromium automation for replay

## Key constraints

- AZERTY keyboard: capture DB stores raw QWERTY positions. Decode: q→a, z→w, ;→m
- frames.app_name (focused=1) is ground truth. ui_events.app_name can go stale.
- Demo data in demo/sample.db — works without live recording daemon
