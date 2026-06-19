#!/usr/bin/env python3
"""
claude-monitor — a full-screen, live terminal dashboard for Claude usage limits.

Run it in its own terminal pane next to Claude Code:

    python3 claude-monitor.py

It refreshes every second and shows token usage, time-to-reset, burn rate and a
predicted "you'll hit the limit at…" time — in the CLAUDE TOKEN MONITOR style.

Data sources (no credentials, no network by default):
  1. Local transcripts  ~/.claude/projects/**/*.jsonl   →  tokens used in the
     current 5-hour block, burn rate, prediction, auto-detected limit.
  2. Cache file written by the status line (claude-limits.py) → the REAL 5h / 7d
     usage % and reset times that Claude Code hands the status line on stdin.
     Whenever a Claude session is running, this is fresh and authoritative.

Optional:
  --live   also query https://api.anthropic.com/api/oauth/usage directly using
           the OAuth token from your macOS Keychain, for real numbers even when
           no Claude session is open. (Reads your own token; off by default.)

Flags:
  --interval SECONDS   refresh rate (default 1)
  --limit TOKENS       override the token limit instead of auto-detecting
  --once               render a single frame and exit (for testing)
  --ascii              ASCII-only bars
  --no-color           disable color

Docs: https://code.claude.com/docs/en/statusline
"""

import argparse
import glob
import json
import os
import shutil
import signal
import sys
import time
from datetime import datetime, timezone

# ──────────────────────────────────────────────────────────────────────────
# Paths
# ──────────────────────────────────────────────────────────────────────────

CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
PROJECTS_DIR = os.environ.get("CLAUDE_LIMITS_PROJECTS_DIR") or os.path.join(CONFIG_DIR, "projects")
CACHE_FILE = os.path.join(CONFIG_DIR, "claude-limits-cache.json")

FIVE_HOURS = 5 * 3600
SEVEN_DAYS = 7 * 86400

# ──────────────────────────────────────────────────────────────────────────
# Colors / glyphs (set up in main once args are known)
# ──────────────────────────────────────────────────────────────────────────


class Theme:
    def __init__(self, color=True, ascii_only=False):
        self.color = color
        self.ascii = ascii_only

        def c(code):
            return "" if not color else f"\033[{code}m"

        self.RESET = c("0")
        self.BOLD = c("1")
        self.DIM = c("2")
        self.GREEN = c("32")
        self.YELLOW = c("33")
        self.RED = c("31")
        self.BRED = c("1;31")
        self.BLUE = c("34")
        self.CYAN = c("36")
        self.BCYAN = c("1;36")
        self.MAGENTA = c("35")
        self.GREY = c("90")
        self.ORANGE = c("38;5;208") if color else ""

        if ascii_only:
            self.FILL = "#"
            self.EMPTY = "-"
            self.RULE = "="
            self.LBR, self.RBR = "[", "]"
        else:
            self.FILL = "█"
            self.EMPTY = "░"
            self.RULE = "═"
            self.LBR, self.RBR = "[", "]"

    def sev_color(self, pct):
        if pct >= 95:
            return self.BRED
        if pct >= 80:
            return self.RED
        if pct >= 50:
            return self.YELLOW
        return self.GREEN


# ──────────────────────────────────────────────────────────────────────────
# Transcript parsing
# ──────────────────────────────────────────────────────────────────────────


def _parse_ts(s):
    """ISO8601 (with Z) → unix epoch seconds, or None."""
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        try:
            return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            return None


# USD per 1M tokens (input, output) by model family. Cache writes bill at
# 1.25x the input rate (5-minute TTL), cache reads at 0.1x.
PRICES = [
    ("fable", (10.0, 50.0)),
    ("opus-4-1", (15.0, 75.0)),
    ("opus-4-0", (15.0, 75.0)),
    ("opus", (5.0, 25.0)),
    ("sonnet", (3.0, 15.0)),
    ("haiku", (1.0, 5.0)),
]
DEFAULT_PRICE = (5.0, 25.0)


def _price_for(model):
    m = (model or "").lower()
    for key, price in PRICES:
        if key in m:
            return price
    return DEFAULT_PRICE


# Per-file parse cache: path -> ((mtime, size), [events]). The monitor loop runs
# every second, so re-parsing unchanged transcripts each tick is pure waste.
_FILE_CACHE = {}


def _parse_file(path):
    """Parse one transcript file into raw usage events (no global dedup/cutoff)."""
    out = []
    try:
        with open(path, "r", errors="replace") as fh:
            for line in fh:
                if '"usage"' not in line or '"assistant"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("type") != "assistant":
                    continue
                msg = obj.get("message") or {}
                usage = msg.get("usage") or {}
                if not usage:
                    continue
                ts = _parse_ts(obj.get("timestamp"))
                if ts is None:
                    continue
                inp = _int(usage.get("input_tokens"))
                o = _int(usage.get("output_tokens"))
                cc = _int(usage.get("cache_creation_input_tokens"))
                cr = _int(usage.get("cache_read_input_tokens"))
                # "Effective" tokens: cache reads are the context re-sent each turn
                # (billed ~0.1x), so weight them down — otherwise a 1M-context
                # session shows an absurd burn rate.
                inp_price, out_price = _price_for(msg.get("model"))
                out.append({
                    "ts": ts,
                    "id": msg.get("id"),
                    "req": obj.get("requestId"),
                    "input": inp, "output": o,
                    "cache_creation": cc, "cache_read": cr,
                    "total": inp + o + cc + int(cr * 0.1),
                    # Real money: output is 5x the input rate, cache writes 1.25x,
                    # cache reads 0.1x — a plain token sum misweights all of these.
                    "usd": (inp * inp_price + cc * inp_price * 1.25
                            + cr * inp_price * 0.1 + o * out_price) / 1e6,
                })
    except OSError:
        return []
    return out


def read_events(max_age=SEVEN_DAYS, now=None):
    """
    Scan transcripts and return a time-sorted list of usage events. Unchanged files
    (same mtime+size) are served from `_FILE_CACHE` instead of being re-parsed.
    """
    if now is None:
        now = time.time()
    cutoff = now - max_age - FIVE_HOURS  # a little slack
    # Claude Code logs the same assistant message several times while it streams
    # (same message id + requestId, different timestamps, same usage) — so the
    # dedup key must NOT include the timestamp, or every re-log double-counts.
    # Keep the largest-usage occurrence per (id, req) in case usage grew.
    by_key = {}

    files = glob.glob(os.path.join(PROJECTS_DIR, "**", "*.jsonl"), recursive=True)
    for path in files:
        try:
            stat = os.stat(path)
        except OSError:
            continue
        if stat.st_mtime < cutoff:
            continue  # whole file is too old to matter
        sig = (stat.st_mtime, stat.st_size)
        cached = _FILE_CACHE.get(path)
        if cached and cached[0] == sig:
            file_events = cached[1]
        else:
            file_events = _parse_file(path)
            _FILE_CACHE[path] = (sig, file_events)

        for e in file_events:
            if e["ts"] < cutoff:
                continue
            if e.get("id") or e.get("req"):
                key = (e.get("id"), e.get("req"))
            else:  # no ids at all — fall back to time+size identity
                key = (round(e["ts"]), e["total"])
            prev = by_key.get(key)
            if prev is None or e["total"] > prev["total"]:
                by_key[key] = e

    events = list(by_key.values())

    # Evict cache entries for files that disappeared so a long-running monitor's
    # _FILE_CACHE stays bounded by the number of existing transcripts.
    for gone in set(_FILE_CACHE) - set(files):
        _FILE_CACHE.pop(gone, None)

    events.sort(key=lambda e: e["ts"])
    return events


def _int(x):
    try:
        return int(x)
    except (ValueError, TypeError):
        return 0


def _floor_hour(ts):
    return ts - (ts % 3600)


def split_blocks(events):
    """
    Split events into 5h windows. A new window starts on a >= 5h idle gap OR once
    activity crosses the anchored 5h boundary (so a continuous >5h marathon is cut
    into successive windows rather than collapsing into one stale block).
    """
    if not events:
        return []
    blocks = []
    cur = [events[0]]
    anchor = _floor_hour(events[0]["ts"])
    for ev in events[1:]:
        gap = (ev["ts"] - cur[-1]["ts"]) >= FIVE_HOURS
        beyond = ev["ts"] >= anchor + FIVE_HOURS
        if gap or beyond:
            blocks.append(cur)
            cur = [ev]
            anchor = _floor_hour(ev["ts"])
        else:
            cur.append(ev)
    blocks.append(cur)
    return blocks


def block_window(block):
    """(anchor, reset_at) for a block — anchor floored to the hour, +5h."""
    anchor = _floor_hour(block[0]["ts"])
    return anchor, anchor + FIVE_HOURS


def current_block(events, now):
    """
    Determine the active 5-hour block from transcript activity.

    A block boundary is a gap of >= 5h between consecutive events. The block
    "anchor" is floored to the start of its hour (matching Claude's hourly-anchored
    windows), and resets 5h after that anchor.

    Returns (block_start, reset_at, tokens_used, events_in_block) or
    (None, None, 0, []) if there's no active block.
    """
    blocks = split_blocks(events)
    if not blocks:
        return None, None, 0, []

    last = blocks[-1]
    anchor, reset_at = block_window(last)
    if now >= reset_at:
        # Last block's window already elapsed — no active block right now.
        return None, None, 0, []

    in_block = [e for e in last if e["ts"] >= anchor]
    used = sum(e["total"] for e in in_block)
    return anchor, reset_at, used, in_block


def burn_rate(events, now, window=1800):
    """Tokens/minute over the last `window` seconds (default 30 min)."""
    start = now - window
    toks = sum(e["total"] for e in events if e["ts"] >= start)
    if toks == 0:
        return 0.0
    # Use elapsed since the first counted event for a fair rate early on.
    counted = [e["ts"] for e in events if e["ts"] >= start]
    elapsed = max(60.0, now - min(counted))
    return toks / (elapsed / 60.0)


def _drop_pre_reset(pts):
    """A 5h window reset shows up as a big drop in the %. Keep only the samples
    after the most recent such drop so we never measure velocity across a reset.
    (Kept in sync with the same helper in claude-limits.py.)"""
    start = 0
    for i in range(1, len(pts)):
        if pts[i]["h5"] < pts[i - 1]["h5"] - 5:  # >5-point drop ⇒ window reset
            start = i
    return pts[start:]


def predict_5h(history, current_pct, reset_at, now, window=1200):
    """
    Project when the 5h window reaches 100% from the recent rate of change of the
    REAL percentage (same method the status line uses — keep in sync with
    claude-limits.py). Returns {vel, eta: epoch|None, ratio} or None when there
    isn't enough signal yet.
    """
    pts = [p for p in (history or []) if p.get("h5") is not None and now - p.get("t", 0) <= window]
    pts = _drop_pre_reset(pts)
    if len(pts) < 2:
        return None
    t0, p0 = pts[0]["t"], pts[0]["h5"]
    t1, p1 = pts[-1]["t"], pts[-1]["h5"]
    dt_min = (t1 - t0) / 60.0
    if dt_min < 1.0:
        return None
    vel = (p1 - p0) / dt_min
    mins_to_reset = (reset_at - now) / 60.0 if reset_at and reset_at > now else None
    sustainable = ((100.0 - current_pct) / mins_to_reset) if (mins_to_reset and current_pct < 100) else None
    ratio = (vel / sustainable) if (sustainable and sustainable > 0 and vel > 0) else None
    eta = now + ((100.0 - current_pct) / vel) * 60.0 if (vel > 0.02 and current_pct < 100) else None
    return {"vel": vel, "eta": eta, "ratio": ratio}


# ──────────────────────────────────────────────────────────────────────────
# Cache (written by the status line) + optional live API
# ──────────────────────────────────────────────────────────────────────────


def read_cache(max_age=900):
    """Real 5h/7d limits cached by claude-limits.py, if fresh (<15 min). The status
    line now reconciles all sessions into one freshest value per window before
    caching, so this is the account-wide number every terminal shows — not whichever
    session happened to write last."""
    try:
        with open(CACHE_FILE) as fh:
            data = json.load(fh)
    except Exception:
        return None
    written = data.get("written_at", 0)
    if time.time() - written > max_age:
        data["_stale"] = True
    return data


def fetch_live():
    """
    Query the OAuth usage endpoint directly (opt-in --live). Reads the user's own
    token from the macOS Keychain. Returns the parsed JSON or None.
    """
    import subprocess
    import urllib.request

    token = None
    # macOS Keychain
    try:
        raw = subprocess.run(
            ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        if raw:
            token = (json.loads(raw).get("claudeAiOauth") or {}).get("accessToken")
    except Exception:
        token = None
    # Linux/Windows fallback file
    if not token:
        try:
            with open(os.path.join(CONFIG_DIR, ".credentials.json")) as fh:
                token = (json.load(fh).get("claudeAiOauth") or {}).get("accessToken")
        except Exception:
            token = None
    if not token:
        return None

    req = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/usage",
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "claude-code/claude-limits",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return None


# ──────────────────────────────────────────────────────────────────────────
# State assembly
# ──────────────────────────────────────────────────────────────────────────


def iso_to_epoch(s):
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def build_state(args, now):
    events = read_events(now=now)
    anchor, reset_at, used, in_block = current_block(events, now)
    rate = burn_rate(events, now)
    block_usd = sum(e.get("usd", 0.0) for e in in_block)

    # Real % + reset, in priority order: --live, then status-line cache.
    # The cache also carries the 5h %-history that powers the prediction below.
    real_5h_pct = real_5h_reset = None
    real_7d_pct = real_7d_reset = None
    source = "transcript"

    cache = read_cache()
    history = (cache or {}).get("history") or []

    live = fetch_live() if args.live else None
    if live:
        fh = live.get("five_hour") or {}
        sd = live.get("seven_day") or {}
        real_5h_pct = fh.get("utilization")
        real_5h_reset = iso_to_epoch(fh.get("resets_at") or "")
        real_7d_pct = sd.get("utilization")
        real_7d_reset = iso_to_epoch(sd.get("resets_at") or "")
        source = "live API"
    elif cache:
        fh = cache.get("five_hour") or {}
        sd = cache.get("seven_day") or {}
        real_5h_pct = fh.get("used_percentage")
        real_5h_reset = fh.get("resets_at")
        real_7d_pct = sd.get("used_percentage")
        real_7d_reset = sd.get("resets_at")
        if cache.get("_stale"):
            age_m = int((now - cache.get("written_at", now)) / 60)
            source = f"status-line cache (stale {age_m}m — no live session?)"
        else:
            source = "status-line cache"

    # A reset time in the past means the window flipped over after the cache was
    # written — its % describes the PREVIOUS window. Showing it would pin the
    # display at the old (often ~100%) value with "Time to Reset: 0m"; fall back
    # to transcript-derived numbers instead.
    if real_5h_reset and real_5h_reset <= now:
        real_5h_pct = real_5h_reset = None
        source += " (5h window flipped — using transcripts)"
    if real_7d_reset and real_7d_reset <= now:
        real_7d_pct = real_7d_reset = None

    # Token limit, in priority order: explicit --limit, derived from real %, auto.
    auto = auto_limit(events, now)
    if args.limit:
        limit = float(args.limit)
        limit_estimated = False
    elif real_5h_pct and used:
        limit = used / (float(real_5h_pct) / 100.0)  # implied by the real %
        limit_estimated = True
    elif auto:
        limit = float(auto)
        limit_estimated = True
    else:
        limit = None  # no baseline yet — don't fake it
        limit_estimated = True

    # Usage %: prefer the authoritative one; else derive from tokens vs limit.
    if real_5h_pct is not None:
        usage_pct = max(0.0, min(100.0, float(real_5h_pct)))
    elif limit:
        usage_pct = max(0.0, min(100.0, 100.0 * used / limit))
    else:
        usage_pct = None  # unknown — render as "—"

    # Reset time: real one wins; else transcript block reset.
    reset = real_5h_reset or reset_at

    tokens_left = max(0, int(limit - used)) if limit else None

    # Predicted end. Prefer the REAL 5h %'s rate of change (account-wide, accurate);
    # fall back to projecting from token burn when there's no %-history yet.
    predicted_basis = "tokens"
    pace_ratio = None
    if rate > 0 and tokens_left and tokens_left > 0:
        predicted_end = now + (tokens_left / rate) * 60
    else:
        predicted_end = None

    if real_5h_pct is not None and history:
        pred = predict_5h(history, float(real_5h_pct), reset, now)
        if pred is not None:
            eta = pred.get("eta")
            # If you'd reset before ever hitting 100%, you're safe this window.
            if eta and reset and eta >= reset - 30:
                eta = None
            predicted_end = eta  # None ⇒ not trending toward the limit / safe
            pace_ratio = pred.get("ratio")
            predicted_basis = "5h%"

    return {
        "now": now,
        "source": source,
        "usage_pct": usage_pct,
        "used": used,
        "limit": limit,
        "limit_estimated": limit_estimated,
        "tokens_left": tokens_left,
        "burn": rate,
        "block_usd": block_usd,
        "block_start": anchor,
        "reset": reset,
        "predicted_end": predicted_end,
        "predicted_basis": predicted_basis,
        "pace_ratio": pace_ratio,
        "seven_day_pct": float(real_7d_pct) if real_7d_pct is not None else None,
        "seven_day_reset": real_7d_reset,
    }


def auto_limit(events, now):
    """
    Estimate the token limit as the largest total in any *past* 5h block,
    excluding the currently-active one (which would otherwise always read 100%).
    Returns 0 when there's no historical baseline yet.
    """
    blocks = split_blocks(events)
    if not blocks:
        return 0
    totals = []
    for b in blocks:
        _, reset = block_window(b)
        if reset > now:
            continue  # skip the active block — it has no completed baseline
        totals.append(sum(e["total"] for e in b))
    return max(totals) if totals else 0


# ──────────────────────────────────────────────────────────────────────────
# Rendering
# ──────────────────────────────────────────────────────────────────────────


def fmt_duration(secs):
    secs = int(max(0, secs))
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d > 0:
        return f"{d}d {h}h"
    if h > 0:
        return f"{h}h {m:02d}m"
    return f"{m}m"


def fmt_clock(epoch):
    if not epoch:
        return "--:--"
    return datetime.fromtimestamp(epoch).strftime("%H:%M")


def usage_bar(t, pct, width, fill_color):
    pct = max(0.0, min(100.0, pct))
    filled = int(round(pct / 100.0 * width))
    filled = min(width, filled)
    bar = (
        f"{fill_color}{t.FILL * filled}{t.RESET}"
        f"{t.RED}{t.EMPTY * (width - filled)}{t.RESET}"
    )
    return f"{t.DIM}{t.LBR}{t.RESET}{bar}{t.DIM}{t.RBR}{t.RESET}"


def render(t, st, width):
    cols = width
    bar_w = max(12, min(40, cols - 38))
    out = []
    pad = " "

    # Header
    title = "CLAUDE TOKEN MONITOR"
    deco = "✦ ✧ ✦" if not t.ascii else "* * *"
    head = f"{deco}  {title}  {deco}" if not t.ascii else f"{deco} {title} {deco}"
    out.append("")
    out.append(pad + f"{t.BCYAN}{head}{t.RESET}")
    out.append(pad + f"{t.BLUE}{t.RULE * min(len(strip_ansi(head)) + 2, cols - 2)}{t.RESET}")
    out.append("")

    # Token usage bar
    up = st["usage_pct"]
    if up is None:
        dot = "⚪" if not t.ascii else "?"
        out.append(
            pad + f"📊 {t.BOLD}Token Usage:{t.RESET}   {dot} "
            f"{usage_bar(t, 0, bar_w, t.GREY)} {t.GREY}—%{t.RESET}"
        )
    else:
        dot = "🟢" if up < 50 else ("🟡" if up < 80 else "🔴")
        if t.ascii:
            dot = "o"
        ucol = t.sev_color(up)
        out.append(
            pad + f"📊 {t.BOLD}Token Usage:{t.RESET}   {dot} "
            f"{usage_bar(t, up, bar_w, ucol)} {ucol}{up:.1f}%{t.RESET}"
        )

    # Time to reset bar (fills up as the window approaches reset)
    if st["reset"]:
        total = FIVE_HOURS
        remaining = max(0, st["reset"] - st["now"])
        elapsed_frac = 100.0 * (total - remaining) / total
        clock = "⏰" if not t.ascii else "T"
        out.append(
            pad + f"⏳ {t.BOLD}Time to Reset:{t.RESET} {clock} "
            f"{usage_bar(t, elapsed_frac, bar_w, t.BLUE)} {t.CYAN}{fmt_duration(remaining)}{t.RESET}"
        )
    out.append("")

    # Tokens line
    used = st["used"]
    limit = st["limit"]
    left = st["tokens_left"]
    tilde = "~" if st["limit_estimated"] else ""
    if limit:
        out.append(
            pad + f"🎯 {t.BOLD}Tokens:{t.RESET}     {t.BOLD}{used:,}{t.RESET} "
            f"{t.GREY}/{t.RESET} {t.DIM}{tilde}{int(limit):,}{t.RESET} "
            f"{t.GREY}({t.RESET}{t.CYAN}{left:,} left{t.RESET}{t.GREY}){t.RESET}"
        )
    else:
        out.append(
            pad + f"🎯 {t.BOLD}Tokens:{t.RESET}     {t.BOLD}{used:,}{t.RESET} "
            f"{t.GREY}used  {t.DIM}(limit unknown — open a Claude session for real %, "
            f"or pass --limit){t.RESET}"
        )
    out.append(
        pad + f"🔥 {t.BOLD}Burn Rate:{t.RESET}  {t.ORANGE}{st['burn']:.1f}{t.RESET} {t.GREY}tokens/min{t.RESET}"
    )
    # API-tariff value of this 5h window (subscription users don't pay per token,
    # but this is what the window's usage would cost at list prices).
    if st.get("block_usd"):
        per_h = ""
        if st.get("block_start") and st["now"] > st["block_start"] + 60:
            hourly = st["block_usd"] / ((st["now"] - st["block_start"]) / 3600.0)
            per_h = f" {t.GREY}(~${hourly:.2f}/h){t.RESET}"
        out.append(
            pad + f"💰 {t.BOLD}Cost:{t.RESET}       {t.GREEN}${st['block_usd']:.2f}{t.RESET} "
            f"{t.GREY}this window at API rates{t.RESET}{per_h}"
        )
    out.append("")

    # Predicted end / reset clock
    if st["predicted_end"]:
        rel = fmt_duration(st["predicted_end"] - st["now"])
        pace = ""
        if st.get("pace_ratio"):
            r = st["pace_ratio"]
            pcol = t.BRED if r >= 1.0 else (t.YELLOW if r >= 0.8 else t.GREEN)
            pace = f"  {pcol}{r:.1f}× pace{t.RESET}"
        pe = f"{t.MAGENTA}{fmt_clock(st['predicted_end'])}{t.RESET} {t.GREY}(in {rel}){t.RESET}{pace}"
    elif st.get("predicted_basis") == "5h%" and (st["usage_pct"] or 0) < 100:
        pe = f"{t.GREEN}safe ✓ resets before limit{t.RESET}"
    else:
        pe = "—"
    out.append(pad + f"🏁 {t.BOLD}Predicted End:{t.RESET} {pe}")
    src_tag = t.DIM + ("  ⟵ from 5h%" if st.get("predicted_basis") == "5h%" else "") + t.RESET
    out.append(pad + f"🔄 {t.BOLD}Token Reset:{t.RESET}   {t.BLUE}{fmt_clock(st['reset'])}{t.RESET}{src_tag}")

    # Weekly (7d) line, if we have real data
    if st["seven_day_pct"] is not None:
        wp = st["seven_day_pct"]
        wcol = t.sev_color(wp)
        wreset = fmt_duration(st["seven_day_reset"] - st["now"]) if st["seven_day_reset"] else ""
        out.append("")
        out.append(
            pad + f"📅 {t.BOLD}Weekly (7d):{t.RESET}   "
            f"{usage_bar(t, wp, bar_w, wcol)} {wcol}{wp:.1f}%{t.RESET}"
            + (f"  {t.GREY}resets in {wreset}{t.RESET}" if wreset else "")
        )
    out.append("")

    # Status footer
    now_clk = datetime.fromtimestamp(st["now"]).strftime("%H:%M:%S")
    if up is None:
        msg, mcol = "Monitoring…", t.GREY
    elif up >= 95:
        msg, mcol = "Critical — near limit!", t.BRED
    elif up >= 80:
        msg, mcol = "Approaching limit", t.RED
    elif up >= 50:
        msg, mcol = "Steady pace", t.YELLOW
    else:
        msg, mcol = "Smooth sailing...", t.CYAN
    pen = "📝" if not t.ascii else ">"
    out.append(
        pad + f"⏰ {t.GREY}{now_clk}{t.RESET} {pen} {mcol}{msg}{t.RESET} "
        f"{t.GREY}| Ctrl+C to exit{t.RESET}"
    )
    out.append(pad + f"{t.DIM}source: {st['source']}{t.RESET}")
    out.append("")
    return "\n".join(out)


def strip_ansi(s):
    import re
    return re.sub(r"\033\[[0-9;]*m", "", s)


# ──────────────────────────────────────────────────────────────────────────
# Main loop
# ──────────────────────────────────────────────────────────────────────────


def main():
    ap = argparse.ArgumentParser(description="Live Claude usage monitor")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--live", action="store_true", help="query the OAuth usage API directly")
    ap.add_argument("--once", action="store_true", help="render one frame and exit")
    ap.add_argument("--ascii", action="store_true")
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args()
    args.limit = args.limit or 0

    color = not args.no_color and (os.environ.get("NO_COLOR") is None) and sys.stdout.isatty()
    if args.once:
        color = not args.no_color and os.environ.get("NO_COLOR") is None
    t = Theme(color=color, ascii_only=args.ascii)

    def cleanup(*_):
        # SystemExit unwinds through the main loop's finally, which restores
        # the cursor — no need to (double-)write the escape codes here.
        sys.exit(0)

    if not args.once:
        signal.signal(signal.SIGINT, cleanup)
        signal.signal(signal.SIGTERM, cleanup)
        sys.stdout.write("\033[?25l")  # hide cursor

    try:
        while True:
            now = time.time()
            size = shutil.get_terminal_size((80, 24))
            # Never let one bad frame kill the monitor — render a degraded line
            # and keep going.
            try:
                st = build_state(args, now)
                frame = render(t, st, size.columns)
            except Exception as e:
                frame = f"\n  {t.RED}monitor: transient error, retrying…{t.RESET}\n  {t.GREY}{type(e).__name__}: {str(e)[:120]}{t.RESET}\n"
            if args.once:
                sys.stdout.write(frame + "\n")
                break
            # Clear + home, then draw.
            sys.stdout.write("\033[H\033[2J" + frame)
            sys.stdout.flush()
            time.sleep(max(0.25, args.interval))
    finally:
        if not args.once:
            sys.stdout.write("\033[?25h\033[0m\n")  # show cursor
            sys.stdout.flush()


if __name__ == "__main__":
    main()
