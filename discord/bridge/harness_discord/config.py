"""Settings: environment first, then Harness' Keys vault (`maxxing keys get`). Nothing secret is ever stored here."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path


def key(name: str) -> str | None:
    v = os.environ.get(name)
    if v:
        return v.strip()
    try:
        r = subprocess.run(["maxxing", "keys", "get", name], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() or None if r.returncode == 0 else None


def harness_url() -> str:
    v = os.environ.get("HARNESS_URL")
    if v:
        return v.rstrip("/")
    try:
        out = subprocess.run(["maxxing", "status"], capture_output=True, text=True, timeout=20).stdout
        m = re.search(r"^URL\s+(\S+)", out, re.M)
        if m:
            return m.group(1).rstrip("/")
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "http://127.0.0.1:8787"


def state_dir() -> Path:
    p = Path(os.environ.get("HD_STATE_DIR") or "/var/lib/claude-maxxing/extensions/discord")
    p.mkdir(parents=True, exist_ok=True)
    return p


DEFAULTS = {
    "owner_id": "",          # the only Discord user the bot listens to
    "button_users": [],      # other Discord ids allowed to press our buttons (the owner always is)
    "button_ttl_s": 1800,    # a button (merge, refuse) works this long after its card was posted
    "approval_snooze_min": 60,  # "Plus tard" on an approval: back in this many minutes
    "pr_repos": [],          # GitHub repos whose PRs waiting for the owner get a card (empty = off)
    "pr_channel": "",        # where the PR cards go (empty = the alerts channel)
    "pr_poll_s": 600,        # how often the PR list is read
    "pr_steward_py": "/root/maxxing/projects/dev/topics/equipe/pr-steward/steward.py",   # the policy (verdict) of the PR Steward
    "guild_id": "",          # the Discord server (empty = the only one the bot is in)
    "reply_mode": "live",    # live = a status message updated while Claude works | final = only the answer
    "relay_feed": True,      # post the Harness notifications feed (alerts, approvals, job reports)
    "relay_agents": True,    # post the results of agents (one thread per agent)
    "relay_bell": True,      # ring in the thread when a turn started elsewhere (web UI) ends in a session with its bell on
    "mirror_web_sessions": False,  # (off by default: too many threads) a thread for every recent session opened in the web UI (renamed / archived with it)
    "project_channels": True,   # a text channel per Harness project (a thread per session); off = only #alerts, #agents… and DMs
    "reactions": True,       # status reactions on your message: hourglass while Claude works, then check mark / cross
    "answer_buttons": True,  # Stop / Regenerate buttons under the final answer of a turn
    "dashboard": True,       # a pinned dashboard message in the alerts channel
    "proactive": True,       # morning task summary, plan above 80 %, failed backup
    "tool_approvals": True,  # post pending tool-call approvals with Allow / Deny / Always buttons (same queue as the web UI and Telegram)
    "feed_skip_sources": [],  # feed sources never posted to Discord (their own channel already shows them, e.g. ["n8n"])
    "n8n_errors": {},        # {"channel": id, "webhook": id}: errors posted there by that Discord webhook become feed events (data only, nothing is run)
    "workspace_dir": "",     # workspace root for /harness files (empty = $HD_WORKSPACE or /root/maxxing)
}
BOOLS = ("relay_feed", "relay_agents", "relay_bell", "mirror_web_sessions", "reactions", "answer_buttons", "dashboard", "proactive", "tool_approvals")


def load_settings() -> dict:
    f = state_dir() / "config.json"
    d = dict(DEFAULTS)
    try:
        raw = json.loads(f.read_text())
        if isinstance(raw, dict):
            d.update(raw)
    except (OSError, ValueError):
        pass
    if os.environ.get("DISCORD_OWNER_ID"):
        d["owner_id"] = os.environ["DISCORD_OWNER_ID"].strip()
    d["owner_id"] = str(d["owner_id"])
    d["guild_id"] = str(d["guild_id"] or "")
    return d
