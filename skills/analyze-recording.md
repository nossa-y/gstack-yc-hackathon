# Recording Analysis Skill

Reconstruct what the user did from the capture database.

## Core Methodology

Reconstruct what the user did — completely. Not just what was on screen. What they
**clicked**, **typed**, **copied**, **pasted**, and were **about to do**.

**Never conclude from one data source. Never conclude from absence in one source.**

### CRITICAL — App identification rule (non-negotiable)

`ui_events.app_name` LIES. The capture system has a stale-app bug: when the user switches
apps, `ui_events` often keeps reporting the PREVIOUS app because no `app_switch`
event is emitted. This has caused wrong conclusions repeatedly.

**Mandatory verification — do this EVERY time:**

```sql
-- Step 1: What do ui_events CLAIM the app was?
SELECT DISTINCT app_name, window_title FROM ui_events
WHERE timestamp BETWEEN '<start>' AND '<end>';

-- Step 2: What do FRAMES (ground truth) say was focused?
SELECT app_name, window_name, focused, browser_url FROM frames
WHERE timestamp BETWEEN '<start>' AND '<end>' AND focused = 1
ORDER BY timestamp ASC;
```

**If they disagree: frames win. Period.** Do not rationalize the disagreement.
Do not say "ui_events window title is specific so it's probably correct."
The frames are literal screenshots of what was on screen. The ui_events app
field is an OS-level label that goes stale. There is no scenario where
ui_events.app_name is right and frames.app_name is wrong.

When this happens, the ui_events (clicks, keystrokes, text) still contain
valid BEHAVIORAL data (what was typed, coordinates, timing) — but the app
attribution is wrong. Use frames to determine WHICH APP, use ui_events to
determine WHAT ACTIONS within that app.

---

### Phase 1 — API-first (fast, structured)

Use the recording daemon REST API at `http://localhost:3030` for the initial picture.
Check the recording daemon API docs if you need parameter details.

**Always add auth:** `curl -H "Authorization: Bearer $CAPTURE_API_KEY"`

**Progressive disclosure — escalate, don't jump to heavy queries:**

```bash
# Step 0: Pre-computed memories (highest signal, lowest cost)
curl -H "Authorization: Bearer $CAPTURE_API_KEY" \
  "http://localhost:3030/memories?q=<keyword>" -o /tmp/sp_memories.json

# Step 1: Activity summary (broad picture — "what was I doing?")
curl -H "Authorization: Bearer $CAPTURE_API_KEY" \
  "http://localhost:3030/activity-summary?start_time=2h%20ago&end_time=now" -o /tmp/sp_summary.json

# Step 2: Search for specific content
curl -H "Authorization: Bearer $CAPTURE_API_KEY" \
  "http://localhost:3030/search?content_type=all&limit=10&start_time=2h%20ago" -o /tmp/sp_search.json

# Step 3: UI elements (buttons, links, form fields)
curl -H "Authorization: Bearer $CAPTURE_API_KEY" \
  "http://localhost:3030/elements?q=<keyword>&start_time=2h%20ago&limit=10" -o /tmp/sp_elements.json

# Step 4: Frame context (accessibility tree + URLs for a specific frame)
curl -H "Authorization: Bearer $CAPTURE_API_KEY" \
  "http://localhost:3030/frames/<frame_id>/context" -o /tmp/sp_frame_ctx.json
```

**Context window protection:** Always write to file first, check size with
`wc -c`, read only first 50-100 lines if over 5KB. Extract with `jq`.

**Decision tree:**
- "What was I doing?" → Step 1 only
- "Summarize my meeting" → Step 2 with `content_type=audio`, no `q` param
- "How long on X?" → Step 1 (`active_minutes` field)
- "Which apps today?" → Step 1
- "What button did I click?" → Step 3 (`role=AXButton`)
- "Show me what I saw" → Step 2 (find frame_id) → Step 4

**If the API is down** (connection refused on 3030), fall back to Phase 2 SQLite.

---

### Phase 2 — SQLite deep investigation (when API isn't enough)

The API is great for structured queries but the raw SQLite gives full flexibility
for deep investigation — cross-table joins, coordinate resolution, FTS with
custom ranking, and state-change tracking across frames.

**DB path:** the capture database (the server passes the path)
**Timestamps are UTC** — adjust for user's timezone (PDT = UTC-7).

#### Layer 1 — Cast wide (no filters)

```sql
SELECT DISTINCT app_name, window_title, COUNT(*) as events
FROM ui_events
WHERE timestamp BETWEEN '<start_utc>' AND '<end_utc>'
GROUP BY app_name, window_title
ORDER BY events DESC;
```

**Never pre-filter by app or URL.** The action is often in a window whose title
doesn't match the keyword you'd expect.

#### Layer 2 — Platform confirmation UI (frames.accessibility_text)

**This is the richest signal source for verifying completed actions.**

When determining whether an action was completed (message sent, form submitted,
task finished), search `frames.accessibility_text` for the platform's own
confirmation UI — toasts, dialogs, status changes, message counts.

```sql
-- Search for platform confirmations
SELECT f.id, f.timestamp, f.window_name,
       SUBSTR(f.accessibility_text,
              INSTR(f.accessibility_text, '<confirmation text>'), 200)
FROM frames f
WHERE f.accessibility_text LIKE '%<confirmation text>%'
ORDER BY f.timestamp ASC;
```

**Ground truth first methodology:** Find ONE confirmed case of the action
completing. Study what it looks like across ALL tables. Build a detection
pattern from that. Then apply to uncertain cases.

Example confirmations by platform:
- LinkedIn: `"invitation to connect was sent"`, `"1 Message"` count, `"Options for the message from Nossa"`
- Gmail: `"Message envoye"` / `"Message sent"` toast
- WhatsApp: `"Sent to [Name], Delivered"` label

#### Layer 3 — Resolve unlabeled clicks via elements

~98% of `AXGroup` clicks have no `element_name`. Resolve via coordinate bounds:

```sql
-- Find frame closest to click time
SELECT id, elements_ref_frame_id FROM frames
WHERE timestamp BETWEEN datetime('<T>', '-1 second') AND datetime('<T>', '+1 second')
ORDER BY ABS(julianday(timestamp) - julianday('<T>')) LIMIT 1;

-- Find element at (x, y) — normalize: x_norm = x/screen_width, y_norm = y/screen_height
SELECT role, text, left_bound, top_bound, width_bound, height_bound
FROM elements
WHERE frame_id = <ref_frame_id>
  AND left_bound <= <x_norm> AND (left_bound + width_bound) >= <x_norm>
  AND top_bound <= <y_norm> AND (top_bound + height_bound) >= <y_norm>
  AND text IS NOT NULL AND text != ''
ORDER BY (width_bound * height_bound) ASC LIMIT 5;
```

#### Layer 4 — Intent signals (NEVER skip)

```sql
-- What was typed/copied in a ±10 second window around a key moment
SELECT timestamp, event_type, text_content, element_name, window_title
FROM ui_events
WHERE timestamp BETWEEN datetime('<T>', '-10 seconds') AND datetime('<T>', '+10 seconds')
  AND event_type IN ('text', 'key', 'clipboard')
ORDER BY timestamp;
```

| Signal sequence | Intent |
|----------------|--------|
| `text` → `AXButton: Submit/Send/Post` | Sent |
| `text` → `AXButton: Discard/Cancel` | Abandoned — **latent task** |
| `text` → no submit, window switch | Abandoned mid-compose — **latent task** |
| Heavy compose → no Discard → navigate to next target | **Likely completed** |
| `AXButton: Copy` → app switch → `clipboard` | Copied to use elsewhere |
| `app_switch` mid-task | Interrupted — note what was interrupted |

#### Layer 5 — State change tracking

Compare the same page at different timestamps to detect transitions:

```sql
SELECT f.timestamp, f.window_name,
       CASE
         WHEN f.accessibility_text LIKE '%Connect%' THEN 'NOT_CONNECTED'
         WHEN f.accessibility_text LIKE '%Message [Name]%' THEN 'CONNECTED'
         WHEN f.accessibility_text LIKE '%1 Message%' THEN 'MSG_SENT'
       END as status
FROM frames f
WHERE f.window_name LIKE '%[target]%'
ORDER BY f.timestamp ASC;
```

#### Layer 6 — FTS search (when you don't know the timestamp)

```sql
SELECT f.id, f.timestamp, f.app_name, f.window_name
FROM frames f JOIN frames_fts fts ON fts.rowid = f.id
WHERE frames_fts MATCH '<keyword>' ORDER BY fts.rank;
```

---

### Investigation methodology — go deeper every time

1. **Don't conclude from one source.** API found nothing? Check SQLite. `ui_events`
   empty? Check `frames.accessibility_text`. Still nothing? Check `elements` via
   coordinates. Check `full_text` (OCR). Check FTS indexes.

2. **Ground truth first.** When verifying if action X happened, find ONE confirmed
   case. Study what it looks like across ALL data sources. Build detection templates.
   Apply to uncertain cases.

3. **Search for the platform's output, not the user's input.** The user's click may
   be unlabeled. The platform's confirmation toast/dialog is always captured in
   `frames.accessibility_text`.

4. **Track state over time.** Before/after frame comparison reveals transitions
   that single-point queries miss.

5. **Build inference chains when signals are missing.** Heavy compose + no Discard +
   navigate away = likely completed. Not definitive, but much better than "not found."

6. **Challenge every "not found" before reporting.** Checklist:
   - Did I check the API (`/memories`, `/activity-summary`, `/elements`)?
   - Did I check `frames.accessibility_text` for platform confirmations?
   - Did I check a wider time window? (action may have happened later)
   - Did I check for behavioral completion patterns?
   - Did I look for a confirmed case to calibrate against?

---

### Output format

Always produce a **timeline narrative**, not a table dump:

```
HH:MM:SS  [App / URL]  What happened + intent
HH:MM:SS  ...
```

End with:
- **What they were doing**: one sentence
- **What they were about to do**: one sentence (if detectable)
- **Latent tasks**: any abandoned drafts, incomplete actions, interrupted flows
- **Confidence**: High / Medium / Low per conclusion

| Signals | Confidence |
|---------|-----------|
| Platform confirmation UI (toast/dialog) | High |
| elements hit + before/after state change | High |
| API activity-summary + search corroboration | High |
| Behavioral inference (compose + no discard + navigate) | Medium |
| Zone heuristic + URL + window change | Medium |
| Raw (x,y) + window title only | Speculative |

---

### Anti-patterns (never do these)

- Do not query one source, find nothing, conclude "nothing happened"
- Do not filter by app/URL before casting wide
- Do not search for the user's "Send" click instead of the platform's confirmation
- Do not report "not sent" without checking `frames.accessibility_text`
- Do not ignore `clipboard` and `key` events
- Do not stop at "they opened the page" — always check what they did *on* the page
- Do not assume AZERTY = QWERTY — the capture system captures raw key positions: q->a, z->w, ;->m
- Do not trust ui_events.app_name over frames — ui_events.app_name can go stale after app switches (no app_switch event emitted). frames.app_name with focused=1 is ground truth
- Do not dump large API responses directly into context — write to file first
