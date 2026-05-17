"""
Nocta Server — Record & Replay Orchestrator
Thin orchestrator: captures start/stop timestamps, delegates analysis to
analyze-recording skill and execution to execute-action skill via claude CLI.
"""

import os
import json
import signal
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__, static_folder=".", static_url_path="")

# --- State ---
state = {
    "phase": "idle",       # idle | recording | analyzing | plan_ready | executing | done | error
    "recording": False,
    "start_time": None,
    "stop_time": None,
    "user_context": None,
    "analysis": None,
    "plan": None,
    "executing": False,
    "logs": [],
    "error": None,
    "_active_process": None,  # Track subprocess for cancellation
}

# --- Config ---
PROJECT_DIR = Path(__file__).parent.resolve()
SKILLS_DIR = PROJECT_DIR / "skills"
CLAUDE_BIN = "claude"
GSTACK_PROFILE = Path(os.environ.get("GSTACK_PROFILE", str(Path.home() / ".gstack" / "chromium-profile")))
BROWSE_BIN = Path(os.environ.get("BROWSE_BIN", str(Path.home() / ".claude" / "skills" / "gstack" / "browse" / "dist" / "browse")))

# Auto-detect capture database
_capture_env = os.environ.get("CAPTURE_DB", "")
if _capture_env and Path(_capture_env).exists():
    CAPTURE_DB = Path(_capture_env)
elif (Path.home() / ".screenpipe" / "db.sqlite").exists():
    CAPTURE_DB = Path.home() / ".screenpipe" / "db.sqlite"
else:
    CAPTURE_DB = PROJECT_DIR / "demo" / "sample.db"

LOCALHOST_FILTERS = {"localhost", "127.0.0.1"}


# --- Helpers ---

def log(message: str, level: str = "info"):
    entry = {
        "time": datetime.now(timezone.utc).isoformat(),
        "message": message,
        "level": level,
    }
    state["logs"].append(entry)
    prefix = {"info": "->", "success": "OK", "error": "!!", "step": ">>"}.get(level, "->")
    print(f"[nocta] {prefix} {message}")


def load_skill(name: str) -> str:
    """Load a skill prompt from the local skills directory."""
    path = SKILLS_DIR / f"{name}.md"
    return path.read_text() if path.exists() else ""


def run_claude_skill(skill_prompt: str, timeout: int = 300) -> str:
    """
    Invoke a Claude Code skill via CLI and return the output.
    Uses -p + --output-format json to force inline execution.
    Pipes prompt via stdin. Tracks process for cancellation.
    """
    proc = subprocess.Popen(
        [CLAUDE_BIN, "-p", "--output-format", "json"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(PROJECT_DIR),
        env=os.environ.copy(),
        preexec_fn=os.setsid,  # Create process group for clean kill
    )
    state["_active_process"] = proc

    try:
        stdout, stderr = proc.communicate(input=skill_prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_active_process()
        raise
    finally:
        state["_active_process"] = None

    if proc.returncode != 0 and not stdout:
        raise Exception(f"claude CLI error: {stderr[:500]}")

    try:
        output = json.loads(stdout)
        return output.get("result", stdout)
    except json.JSONDecodeError:
        return stdout


def kill_active_process():
    """Kill the active claude subprocess and its children."""
    proc = state.get("_active_process")
    if proc and proc.poll() is None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                pass
    state["_active_process"] = None


# --- GBrain Integration ---

def save_to_gbrain(plan: dict):
    """Save learned action pattern to gbrain for future recall."""
    summary = plan.get("summary", "unknown action")
    slug = f"nocta/actions/{summary.lower().replace(' ', '-').replace('/', '-')[:50]}"

    apps = ", ".join(plan.get("apps", []))
    steps = "\n".join(f"  {i+1}. {s}" for i, s in enumerate(plan.get("steps", [])))
    template = json.dumps(plan.get("template", {}), indent=2)

    content = (
        f"# {summary}\n\n"
        f"**Apps:** {apps}\n"
        f"**Domains:** {', '.join(plan.get('domains', []))}\n"
        f"**Start URL:** {plan.get('start_url', 'N/A')}\n\n"
        f"## Steps\n{steps}\n\n"
        f"## Template\n```json\n{template}\n```\n"
    )

    try:
        result = subprocess.run(
            ["gbrain", "put", slug],
            input=content,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            log(f"Saved to brain: {slug}", "success")
        else:
            log(f"Brain save failed: {result.stderr[:100]}", "error")
    except FileNotFoundError:
        log("gbrain not installed, skipping memory save", "info")
    except Exception as e:
        log(f"Brain save error: {e}", "error")


def search_gbrain(query: str) -> str:
    """Search gbrain for similar past action patterns."""
    try:
        result = subprocess.run(
            ["gbrain", "search", query, "--limit", "3"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except FileNotFoundError:
        return ""
    except Exception:
        return ""


# --- Cookie Management ---

def has_cookies(domain: str) -> bool:
    """Check if gstack chromium profile already has cookies for a domain."""
    cookie_db = GSTACK_PROFILE / "Default" / "Cookies"
    if not cookie_db.exists():
        return False
    try:
        db = sqlite3.connect(str(cookie_db))
        count = db.execute(
            "SELECT COUNT(*) FROM cookies WHERE host_key LIKE ?",
            (f"%{domain}%",)
        ).fetchone()[0]
        db.close()
        return count > 0
    except Exception:
        return False


def import_cookie_silent(domain: str, chrome_profile_dir: str) -> bool:
    """
    Non-interactive cookie import: no picker UI, no user action needed.
    browse cookie-import-browser chrome --domain <domain> --profile <profile_dir>
    """
    if not BROWSE_BIN.exists():
        log("Cookie import tool not found.", "error")
        return False

    try:
        result = subprocess.run(
            [str(BROWSE_BIN), "cookie-import-browser", "chrome",
             "--domain", domain, "--profile", chrome_profile_dir],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(PROJECT_DIR),
        )
        if result.returncode == 0:
            log(f"Imported cookies for {domain} from {chrome_profile_dir}.", "success")
            return True
        else:
            log(f"Cookie import failed for {domain}: {result.stderr[:200]}", "error")
            return False
    except subprocess.TimeoutExpired:
        log(f"Cookie import timed out for {domain}.", "error")
        return False


def ensure_all_cookies(domains: list, chrome_profile: str):
    """
    Import cookies for ALL domains from the correct Chrome profile.
    Non-interactive — no picker, no user action.
    """
    if not domains:
        return

    # Use chrome_profile directly as directory name
    profile_dir = chrome_profile if chrome_profile else "Default"
    log(f"Chrome profile: {chrome_profile} -> {profile_dir}", "info")

    # Expand domains: for "mail.google.com", also import "google.com"
    all_domains = set()
    for d in domains:
        # Filter out localhost/Nocta UI
        if any(local in d for local in LOCALHOST_FILTERS):
            continue
        all_domains.add(d)
        # Add parent domain (e.g. mail.google.com -> google.com)
        parts = d.split(".")
        if len(parts) > 2:
            parent = ".".join(parts[-2:])
            all_domains.add(parent)

    for domain in sorted(all_domains):
        if has_cookies(domain):
            log(f"Cookies for {domain}: already present.", "success")
        else:
            log(f"Importing cookies for {domain}...", "step")
            import_cookie_silent(domain, profile_dir)


# --- Routes ---

@app.route("/")
def index():
    return send_from_directory(".", "index.html")


@app.route("/api/start", methods=["POST"])
def start_recording():
    state["recording"] = True
    state["phase"] = "recording"
    state["start_time"] = datetime.now(timezone.utc).isoformat()
    state["stop_time"] = None
    state["analysis"] = None
    state["plan"] = None
    state["error"] = None
    state["logs"] = []
    log("Recording started. Do your thing.", "step")
    return jsonify({"status": "recording", "start_time": state["start_time"]})


@app.route("/api/stop", methods=["POST"])
def stop_recording():
    state["recording"] = False
    state["stop_time"] = datetime.now(timezone.utc).isoformat()
    data = request.get_json() or {}
    state["user_context"] = data.get("context", "")
    state["phase"] = "stopped"
    log("Recording stopped.", "success")
    return jsonify({
        "status": "stopped",
        "start_time": state["start_time"],
        "stop_time": state["stop_time"],
    })


@app.route("/api/analyze", methods=["POST"])
def analyze():
    if not state["start_time"] or not state["stop_time"]:
        return jsonify({"error": "No recording window set"}), 400
    if state["phase"] == "analyzing":
        return jsonify({"error": "Already analyzing"}), 409

    thread = threading.Thread(target=run_analysis, daemon=True)
    thread.start()
    return jsonify({"status": "analyzing"})


@app.route("/api/update-plan", methods=["POST"])
def update_plan():
    """User edited the plan before executing."""
    if not state["plan"]:
        return jsonify({"error": "No plan to update"}), 400

    data = request.get_json() or {}
    plan = state["plan"]

    if "steps" in data:
        plan["steps"] = data["steps"]
    if "data_used" in data:
        plan["data_used"] = data["data_used"]
    if "summary" in data:
        plan["summary"] = data["summary"]

    state["plan"] = plan
    log("Plan updated by user.", "info")
    return jsonify({"plan": plan})


@app.route("/api/execute", methods=["POST"])
def execute():
    if not state["plan"]:
        return jsonify({"error": "No plan to execute. Run /analyze first."}), 400
    if state["executing"]:
        return jsonify({"error": "Already executing"}), 409

    thread = threading.Thread(target=run_execution, daemon=True)
    thread.start()
    return jsonify({"status": "executing"})


@app.route("/api/cancel", methods=["POST"])
def cancel():
    """Kill any running analysis or execution."""
    was_running = state["phase"] in ("analyzing", "executing", "awaiting_cookies")

    kill_active_process()

    state["executing"] = False
    state["phase"] = "idle" if not state.get("plan") else "plan_ready"
    state["error"] = None

    if was_running:
        log("Cancelled by user.", "error")

    return jsonify({"status": "cancelled"})


@app.route("/api/status", methods=["GET"])
def status():
    return jsonify({
        "phase": state["phase"],
        "recording": state["recording"],
        "start_time": state["start_time"],
        "stop_time": state["stop_time"],
        "analysis": (state["analysis"] or "")[:3000],
        "plan": state["plan"],
        "executing": state["executing"],
        "logs": state["logs"][-50:],
        "error": state["error"],
    })


# --- Analysis ---

def run_analysis():
    state["phase"] = "analyzing"
    state["error"] = None

    try:
        log("Running analyze-recording skill...", "step")
        log(f"Window: {state['start_time']} -> {state['stop_time']}", "info")
        log(f"Capture DB: {CAPTURE_DB}", "info")

        user_note = ""
        if state["user_context"]:
            user_note = f' The user added: "{state["user_context"]}"'
            log(f"User context: {state['user_context']}", "info")

        skill = load_skill("analyze-recording")
        prompt = (
            f'{skill}\n\n'
            f'ARGUMENTS: What was the user trying to accomplish between {state["start_time"]} and {state["stop_time"]}? '
            f'And what REMAINS to be done?{user_note}\n\n'
            f'The recording shows the user STARTING a task. Your job is to figure out:\n'
            f'1. What is the user\'s goal? (not just what they clicked -- what they\'re trying to accomplish)\n'
            f'2. What did they already do? (completed portion)\n'
            f'3. What\'s LEFT to finish? (this is the important part)\n\n'
            f'The steps you produce will be executed by a BROWSER AUTOMATION AGENT, not by the user. '
            f'Never include steps like "open Nocta", "wait for analysis", "review the plan". '
            f'Only include steps the agent performs in the browser: navigate, click, type, send.\n\n'
            f'Look beyond the recorded action. Check OTHER visible content during the recording:\n'
            f'- Other browser tabs open (lists, spreadsheets, CRMs, contact pages)\n'
            f'- Content visible in accessibility_text that wasn\'t the focus\n'
            f'- If the user did one instance of a repetitive task, look for remaining targets on screen\n'
            f'- Unfinished drafts, partially filled forms, unsent messages\n\n'
            f'After your timeline, output a JSON block (```json) with this structure:\n'
            f'{{"summary": "what the user is trying to accomplish (the goal, not just what was observed)", '
            f'"apps": ["Gmail", "LinkedIn", "...all apps/sites needed to complete the work"], '
            f'"start_url": "url to begin the remaining work from", '
            f'"domains": ["...ALL domains needed, exclude localhost"], '
            f'"chrome_profile": "profile name from frame window_name (e.g. Default, Profile 1)", '
            f'"completed": "what the user already did (one sentence)", '
            f'"remaining_work": "what still needs to be done (one sentence)", '
            f'"steps": ["step 1", "step 2", "...steps to FINISH the remaining work, not replay what was done"], '
            f'"template": {{"field": "value that stays the same across repetitions, e.g. subject line, message body"}}, '
            f'"targets": [{{"name": "target 1 details"}}, {{"name": "target 2"}}], '
            f'"requires_auth": true/false}}'
        )

        log("Querying Screenpipe data (frames, ui_events, elements, clipboard)...", "info")
        output = run_claude_skill(prompt, timeout=300)
        state["analysis"] = output
        log("Screenpipe research complete.", "success")

        preview = output[:200].replace("\n", " ")
        log(f"Found: {preview}...", "info")

        log("Extracting structured plan...", "step")
        plan = extract_json(output)
        state["plan"] = plan

        log(f"Goal: {plan.get('summary', '?')}", "success")
        if plan.get("completed"):
            log(f"Done: {plan['completed']}", "info")
        if plan.get("remaining_work"):
            log(f"Remaining: {plan['remaining_work']}", "step")
        domains = plan.get("domains", [plan.get("domain", "?")])
        apps = plan.get("apps", [plan.get("app", "?")])
        if isinstance(apps, str):
            apps = [apps]
        log(f"Apps: {', '.join(apps)} | Domains: {', '.join(domains)}", "info")
        if plan.get("chrome_profile"):
            log(f"Chrome profile: {plan['chrome_profile']}", "info")
        for i, step in enumerate(plan.get("steps", []), 1):
            log(f"Step {i}: {step}", "info")
        targets = plan.get("targets", [])
        if targets and isinstance(targets, list):
            log(f"Targets ({len(targets)}): {json.dumps(targets)[:200]}", "info")
        if plan.get("template"):
            log(f"Template: {json.dumps(plan['template'])[:200]}", "info")

        state["phase"] = "plan_ready"

        # Save learned pattern to gbrain
        save_to_gbrain(plan)

        log("Ready to execute.", "success")

    except Exception as e:
        if state["phase"] == "idle":  # Was cancelled
            return
        state["error"] = str(e)
        state["phase"] = "error"
        err_msg = str(e)
        if "timed out" in err_msg:
            log("Skill timed out. Try a shorter recording.", "error")
        else:
            log(f"Error: {err_msg[:300]}", "error")


# --- Execution ---

def run_execution():
    state["executing"] = True
    state["phase"] = "executing"
    state["error"] = None

    plan = state["plan"]
    domains = plan.get("domains", [plan.get("domain", "")])
    domains = [d for d in domains if d]  # filter empties
    chrome_profile = plan.get("chrome_profile", "")
    start_url = plan.get("start_url", "")

    try:
        # Search gbrain for similar past patterns
        brain_context = ""
        summary = plan.get("summary", "")
        if summary:
            log("Searching brain for similar past actions...", "step")
            brain_context = search_gbrain(summary)
            if brain_context:
                log(f"Found brain context ({len(brain_context)} chars)", "success")
            else:
                log("No prior patterns found in brain.", "info")

        # Step 1: Import cookies for ALL domains, silently
        if plan.get("requires_auth", False) and domains:
            log("Importing cookies for all domains...", "step")
            ensure_all_cookies(domains, chrome_profile)

            if state["phase"] == "idle":  # cancelled
                return
            state["phase"] = "executing"

        # Step 2: Pre-open browser with gstack profile at start URL
        if start_url:
            log(f"Opening browser at {start_url}...", "step")
            subprocess.run(["agent-browser", "close"], capture_output=True, timeout=5)
            time.sleep(1)
            result = subprocess.run(
                ["agent-browser", "--profile", str(GSTACK_PROFILE), "--headed",
                 "open", start_url],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode == 0:
                log("Browser opened and ready.", "success")
                time.sleep(2)
            else:
                log(f"Browser open failed: {result.stderr[:200]}", "error")

        # Step 3: Call execute-action skill -- browser is already open with cookies
        steps_text = "\n".join(f"  {i+1}. {s}" for i, s in enumerate(plan.get("steps", [])))
        domains_str = ", ".join(domains)
        template_text = json.dumps(plan.get("template", {}), indent=2)
        targets_text = json.dumps(plan.get("targets", []), indent=2)

        skill = load_skill("execute-action")

        # Build brain context section if available
        brain_section = ""
        if brain_context:
            brain_section = (
                f'\n\nPRIOR PATTERNS FROM BRAIN (use as reference, not gospel):\n'
                f'{brain_context}\n'
            )

        execute_prompt = (
            f'{skill}\n\n'
            f'{plan.get("summary", "Complete the remaining work")}.\n\n'
            f'What the user already did: {plan.get("completed", "started the task")}\n'
            f'What remains: {plan.get("remaining_work", "finish it")}\n\n'
            f'Details:\n'
            f'- Apps: {", ".join(plan.get("apps", [plan.get("app", "browser")]))}\n'
            f'- Start URL: {start_url or "N/A"}\n'
            f'- Domains: {domains_str}\n'
            f'- Steps to complete:\n{steps_text}\n'
            f'- Template (stays the same): {template_text}\n'
            f'- Targets (process each): {targets_text}\n'
            f'- Auth required: {plan.get("requires_auth", False)}\n\n'
            f'IMPORTANT: The browser is ALREADY OPEN at {start_url} with cookies '
            f'pre-loaded for {domains_str}. Do NOT close the browser, do NOT run '
            f'cookie-import-browser, do NOT ask the user for cookies. The page is '
            f'loaded and ready -- just take a snapshot and start acting.\n'
            f'{brain_section}'
        )

        log(f"Executing: {plan.get('summary', '...')}", "step")
        log("Calling execute-action skill...", "info")

        output = run_claude_skill(execute_prompt, timeout=300)

        # Check if cancelled during execution
        if state["phase"] != "executing":
            return

        state["phase"] = "done"
        log("Execution complete.", "success")

        for line in (output or "").split("\n")[:20]:
            if line.strip():
                log(line.strip(), "info")

    except subprocess.TimeoutExpired:
        if state["phase"] == "idle":  # Cancelled
            return
        state["error"] = "Execution timed out (5 min)"
        state["phase"] = "error"
        log("Execution timed out.", "error")
    except Exception as e:
        if state["phase"] == "idle":  # Cancelled
            return
        state["error"] = str(e)
        state["phase"] = "error"
        log(f"Execution error: {e}", "error")
    finally:
        state["executing"] = False


# --- Utilities ---

def extract_json(text: str) -> dict:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    if "```json" in text:
        block = text.split("```json", 1)[1].split("```", 1)[0]
        return json.loads(block.strip())
    if "```" in text:
        block = text.split("```", 1)[1].split("```", 1)[0]
        try:
            return json.loads(block.strip())
        except json.JSONDecodeError:
            pass

    start = text.find("{")
    end = text.rfind("}") + 1
    if start != -1 and end > start:
        return json.loads(text[start:end])

    raise ValueError(f"No JSON found in output: {text[:200]}")


# --- Main ---

if __name__ == "__main__":
    env_path = PROJECT_DIR / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                key, val = line.split("=", 1)
                os.environ.setdefault(key.strip(), val.strip())

    print(f"[nocta] Capture DB: {CAPTURE_DB}")
    if CAPTURE_DB == PROJECT_DIR / "demo" / "sample.db":
        print("[nocta] Using demo data (no live recording daemon detected)")

    print("[nocta] Starting on http://localhost:7777")
    app.run(host="0.0.0.0", port=7777, debug=False)
