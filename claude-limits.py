#!/usr/bin/env python3
"""
claude-limits — a Claude Code status line that shows your usage limits.

Claude Code feeds this script a JSON object on stdin every time it renders the
status bar. Since v2.1.80 that JSON includes a `rate_limits` block for Claude.ai
(Pro/Max) subscribers, populated after the first API response in a session:

    {
      "model":          { "display_name": "Opus 4.8" },
      "context_window": { "used_percentage": 8 },
      "cost":           { "total_cost_usd": 0.0123 },
      "rate_limits": {
        "five_hour": { "used_percentage": 23.5, "resets_at": 1738425600 },
        "seven_day": { "used_percentage": 41.2, "resets_at": 1738857600 }
      }
    }

This script renders those limits as color-coded bars with a live reset
countdown. No network calls, no tokens, no keychain — it only reads the JSON
Claude Code already hands it.

Configuration (all optional, via environment variables):
    CLAUDE_LIMITS_STYLE     dashboard | full | compact | minimal  (default: full)
    CLAUDE_LIMITS_BAR_WIDTH  integer bar length            (default: 10)
    CLAUDE_LIMITS_SHOW       comma list of segments to show, in order.
                             Available: model,5h,7d,ctx,cost
                             (default: model,5h,7d,ctx)
    CLAUDE_LIMITS_BORDER    rainbow | plain | off  — frame around the dashboard
                             (default: rainbow; dashboard style only)
    CLAUDE_LIMITS_BORDER_ANIM flow the rainbow over time (default: on; set 0 to
                             freeze). Needs settings.json "refreshInterval": 1.
    CLAUDE_LIMITS_BORDER_SPEED seconds for one full lap of the gradient (default
                             24 — longer = smaller per-tick hue step = smoother)
    CLAUDE_LIMITS_NO_COLOR  set to 1 to disable ANSI color (also plainens the frame)
    CLAUDE_LIMITS_ASCII     set to 1 for ASCII-only bars + frame (no unicode)
    NO_COLOR                standard env var, also disables color

Docs: https://code.claude.com/docs/en/statusline
"""

import colorsys
import contextlib
import json
import os
import re
import sys
import time
import unicodedata

try:
    import fcntl  # POSIX advisory file locking (macOS/Linux)
except ImportError:  # pragma: no cover - Windows
    fcntl = None

# ──────────────────────────────────────────────────────────────────────────
# Config
# ──────────────────────────────────────────────────────────────────────────


def _env(name, default=""):
    return os.environ.get(name, default).strip()


STYLE = _env("CLAUDE_LIMITS_STYLE", "full").lower() or "full"
NO_COLOR = bool(_env("CLAUDE_LIMITS_NO_COLOR") or _env("NO_COLOR"))
ASCII_ONLY = bool(_env("CLAUDE_LIMITS_ASCII"))

# Rainbow frame around the dashboard. `rainbow` (default) draws a 24-bit gradient
# box; `plain` draws an uncolored box; `off`/`0`/`none` disables it. The frame is
# only drawn for STYLE=dashboard (the multi-line "bar"); single-line styles are
# left bare. Color is suppressed automatically under NO_COLOR.
BORDER = _env("CLAUDE_LIMITS_BORDER", "rainbow").lower() or "rainbow"
BORDER_ON = STYLE == "dashboard" and BORDER not in ("0", "off", "none", "false", "no")
RAINBOW = BORDER_ON and not NO_COLOR and BORDER not in ("plain", "mono", "solid")
# Animate the rainbow: rotate the hue over time so the colors flow around the
# frame. On by default; each render advances the phase, so the motion is only as
# smooth as the status line refresh (set settings.json "refreshInterval": 1 for
# ~1 fps when idle). BORDER_SPEED = seconds for one full lap of the gradient.
BORDER_ANIM = _env("CLAUDE_LIMITS_BORDER_ANIM", "1") not in ("0", "false", "off", "no")
try:
    BORDER_SPEED = float(_env("CLAUDE_LIMITS_BORDER_SPEED", "24"))
except ValueError:
    BORDER_SPEED = 24.0
if BORDER_SPEED <= 0:
    BORDER_SPEED = 24.0

try:
    BAR_WIDTH = max(4, int(_env("CLAUDE_LIMITS_BAR_WIDTH", "10")))
except ValueError:
    BAR_WIDTH = 10

# compact / minimal shrink the bars unless the user overrode the width.
if "CLAUDE_LIMITS_BAR_WIDTH" not in os.environ:
    if STYLE == "compact":
        BAR_WIDTH = 6
    elif STYLE == "minimal":
        BAR_WIDTH = 0  # minimal => no bars at all

_default_show = "model,5h,7d,ctx"
SHOW = [s.strip() for s in _env("CLAUDE_LIMITS_SHOW", _default_show).split(",") if s.strip()]

# Context-full popup: notify (macOS) + visual warning when ctx >= this %.
try:
    CTX_WARN = float(_env("CLAUDE_LIMITS_CTX_WARN", "80"))
except ValueError:
    CTX_WARN = 80.0
try:
    LIMIT_WARN = float(_env("CLAUDE_LIMITS_LIMIT_WARN", "90"))
except ValueError:
    LIMIT_WARN = 90.0
NOTIFY = _env("CLAUDE_LIMITS_NOTIFY", "1") not in ("0", "false", "off", "no")

# How often (seconds) to record a 5h-% history sample for the predicted-end line.
HISTORY_INTERVAL = 15

CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
CACHE_PATH = os.path.join(CONFIG_DIR, "claude-limits-cache.json")
NOTIFY_PATH = os.path.join(CONFIG_DIR, "claude-limits-notify.json")

FILLED = "#" if ASCII_ONLY else "█"
EMPTY = "-" if ASCII_ONLY else "░"
SEP = " │ " if not ASCII_ONLY else " | "

# Frame glyphs: rounded box-drawing, or ASCII fallback.
if ASCII_ONLY:
    BOX_TL, BOX_TR, BOX_BL, BOX_BR, BOX_HZ, BOX_VT = "+", "+", "+", "+", "-", "|"
    ELLIPSIS = "~"
else:
    BOX_TL, BOX_TR, BOX_BL, BOX_BR, BOX_HZ, BOX_VT = "╭", "╮", "╰", "╯", "─", "│"
    ELLIPSIS = "…"

# Visible columns the frame steals from the content (│ + space on each side).
BORDER_PAD = 4 if BORDER_ON else 0

# ──────────────────────────────────────────────────────────────────────────
# Color
# ──────────────────────────────────────────────────────────────────────────

RESET = "" if NO_COLOR else "\033[0m"
DIM = "" if NO_COLOR else "\033[2m"
BOLD = "" if NO_COLOR else "\033[1m"


def _c(code):
    return "" if NO_COLOR else f"\033[{code}m"


GREEN = _c("32")
YELLOW = _c("33")
RED = _c("31")
BRED = _c("1;31")  # bold red
CYAN = _c("36")
BLUE = _c("34")
MAGENTA = _c("35")
ORANGE = _c("38;5;208")
GREY = _c("90")


def color_for(pct):
    """Pick a color by how close the usage is to the limit."""
    if pct >= 95:
        return BRED
    if pct >= 80:
        return RED
    if pct >= 50:
        return YELLOW
    return GREEN


# ──────────────────────────────────────────────────────────────────────────
# Rainbow frame
#
# Wrap the multi-line dashboard in a box whose border runs a smooth 24-bit hue
# gradient once around the perimeter (seamless at the start corner). Aligning the
# right edge needs the *visible* width of each line — content mixes zero-width
# ANSI escapes with double-width emoji — so widths come from East Asian Width
# (W/F → 2, combining/ZWJ/variation-selectors → 0, else 1), which matches how
# modern terminals (e.g. Ghostty) lay these glyphs out.
# ──────────────────────────────────────────────────────────────────────────

_ANSI_RE = re.compile(r"\033\[[0-9;]*[A-Za-z]")
# Either a whole ANSI escape or a single character — used to walk a colored
# string without slicing through an escape sequence.
_TOKEN_RE = re.compile(r"\033\[[0-9;]*[A-Za-z]|.", re.S)
_ZERO_WIDTH = frozenset((0x200D, 0xFE0E, 0xFE0F))  # ZWJ, VS-15, VS-16


def _char_width(ch):
    """Rendered columns for a single character (0 for zero-width/combining)."""
    if ord(ch) in _ZERO_WIDTH or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _visible_width(s):
    """Rendered column count of `s`, ignoring ANSI escapes and counting emoji
    (East Asian wide/fullwidth) as two columns."""
    return sum(_char_width(ch) for ch in _ANSI_RE.sub("", s))


def _truncate_visible(s, max_w):
    """Cut `s` to at most `max_w` rendered columns without splitting an ANSI
    escape or a wide glyph. Appends an ellipsis + reset when it actually trims,
    so a truncated line never bleeds color past its end."""
    if max_w <= 0:
        return RESET
    if _visible_width(s) <= max_w:
        return s
    budget = max_w - _char_width(ELLIPSIS)
    out, w = [], 0
    for m in _TOKEN_RE.finditer(s):
        tok = m.group(0)
        if tok.startswith("\033"):  # ANSI escape — keep, costs no columns
            out.append(tok)
            continue
        cw = _char_width(tok)
        if w + cw > budget:
            break
        out.append(tok)
        w += cw
    return "".join(out) + ELLIPSIS + RESET


def _hue(t):
    """Hue fraction t∈[0,1) → a 24-bit foreground SGR escape (bright, saturated)."""
    r, g, b = colorsys.hsv_to_rgb(t % 1.0, 0.85, 1.0)
    return f"\033[38;2;{int(r * 255)};{int(g * 255)};{int(b * 255)}m"


def rainbow_box(body, phase=0.0):
    """Frame `body` (a multi-line string) in a rainbow border. Returns it
    unchanged when the frame is disabled or anything unexpected happens — the
    status line must never break the render."""
    if not BORDER_ON or not body:
        return body
    try:
        lines = body.split("\n")
        # Clamp the box to the terminal: the frame itself eats BORDER_PAD columns
        # (│ + space on each side), so content may use at most cols - BORDER_PAD.
        # Lines longer than that (a long model name, a wide predicted-end line)
        # are ellipsized rather than allowed to wrap and shatter the box.
        cap = max(1, term_cols() - BORDER_PAD)
        inner = min(max(_visible_width(ln) for ln in lines), cap)
        if inner <= 0:
            return body
        trimmed = [_truncate_visible(ln, inner) for ln in lines]
        padded = [ln + " " * (inner - _visible_width(ln)) for ln in trimmed]

        n = len(lines)
        span = inner + 2          # horizontal run incl. the one-space padding
        edge = span + 2           # full top/bottom width incl. both corners
        total = 2 * edge + 2 * n  # perimeter cells, for a single hue cycle

        def paint(idx, ch):
            if not RAINBOW:
                return ch
            return f"{_hue(idx / total + phase)}{ch}{RESET}"

        # Top: ╭──╮  (perimeter indices 0 … edge-1, left→right)
        top = "".join(
            paint(k, BOX_TL if k == 0 else BOX_TR if k == edge - 1 else BOX_HZ)
            for k in range(edge)
        )
        # Bottom: ╰──╯ drawn left→right, but its hue walks right→left so the
        # gradient stays continuous coming up the right side and down the left.
        base_b = edge + n
        bottom = "".join(
            paint(base_b + (edge - 1 - j),
                  BOX_BL if j == 0 else BOX_BR if j == edge - 1 else BOX_HZ)
            for j in range(edge)
        )

        out = [top]
        base_l = edge + n + edge
        for r, ln in enumerate(padded):
            left = paint(base_l + (n - 1 - r), BOX_VT)  # left side: bottom→top
            right = paint(edge + r, BOX_VT)             # right side: top→bottom
            out.append(f"{left} {ln} {right}")
        out.append(bottom)
        return "\n".join(out)
    except Exception:
        return body


# ──────────────────────────────────────────────────────────────────────────
# Rendering helpers
# ──────────────────────────────────────────────────────────────────────────


def bar(pct):
    """A fixed-width usage bar, colored by severity. Empty string if disabled."""
    if BAR_WIDTH <= 0:
        return ""
    pct = max(0.0, min(100.0, pct))
    filled = int(round(pct / 100.0 * BAR_WIDTH))
    filled = min(BAR_WIDTH, filled)
    col = color_for(pct)
    return f"{col}{FILLED * filled}{GREY}{EMPTY * (BAR_WIDTH - filled)}{RESET}"


def fmt_pct(pct):
    col = color_for(pct)
    return f"{col}{pct:.0f}%{RESET}"


def fmt_countdown(resets_at):
    """resets_at is unix epoch seconds → human 'in 2h11m' style remaining."""
    if not resets_at:
        return ""
    try:
        remaining = int(resets_at) - int(time.time())
    except (ValueError, TypeError):
        return ""
    if remaining <= 0:
        return "now"
    d, rem = divmod(remaining, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d > 0:
        return f"{d}d{h}h"
    if h > 0:
        return f"{h}h{m:02d}m"
    return f"{m}m"


def segment_window(label, win):
    """Render one rate-limit window (5h or 7d). Returns None if absent."""
    if not isinstance(win, dict):
        return None
    pct = win.get("used_percentage")
    if pct is None:
        return None
    try:
        pct = float(pct)
    except (ValueError, TypeError):
        return None

    parts = [f"{DIM}{label}{RESET}"]
    b = bar(pct)
    if b:
        parts.append(b)
    parts.append(fmt_pct(pct))

    countdown = fmt_countdown(win.get("resets_at"))
    if countdown and STYLE != "minimal":
        parts.append(f"{GREY}{countdown}{RESET}")

    return " ".join(parts)


# ──────────────────────────────────────────────────────────────────────────
# Dashboard mode — a compact multi-line mini-monitor, in the same terminal.
# Enable with CLAUDE_LIMITS_STYLE=dashboard
# ──────────────────────────────────────────────────────────────────────────


def term_cols(default=80):
    """Claude Code (v2.1.153+) sets COLUMNS to the live terminal width."""
    try:
        return max(40, int(os.environ.get("COLUMNS", default)))
    except (ValueError, TypeError):
        return default


def session_burn(transcript_path, window=1800):
    """
    Effective tokens/min over the last `window` seconds, read cheaply from the
    TAIL of the current session transcript only (one file, bounded read).
    Returns 0.0 on any problem.
    """
    if not transcript_path or not os.path.exists(transcript_path):
        return 0.0
    try:
        size = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as fh:
            if size > 524288:  # only the last 512 KB
                fh.seek(-524288, os.SEEK_END)
                fh.readline()  # drop the partial first line
            chunk = fh.read().decode("utf-8", "replace")
    except OSError:
        return 0.0

    now = time.time()
    start = now - window
    # Streaming logs the same assistant message several times (same message id +
    # requestId, same usage) — dedupe or the burn rate roughly doubles.
    best = {}  # (msg id, requestId) -> (ts, effective tokens)
    for line in chunk.splitlines():
        if '"usage"' not in line or '"assistant"' not in line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") != "assistant":
            continue
        ts = _parse_iso(obj.get("timestamp"))
        if ts is None or ts < start:
            continue
        msg = obj.get("message") or {}
        u = msg.get("usage") or {}
        eff = (
            _int(u.get("input_tokens"))
            + _int(u.get("output_tokens"))
            + _int(u.get("cache_creation_input_tokens"))
            + int(_int(u.get("cache_read_input_tokens")) * 0.1)
        )
        key = (msg.get("id"), obj.get("requestId"))
        if key == (None, None):
            key = (round(ts), eff)
        prev = best.get(key)
        if prev is None or eff > prev[1]:
            best[key] = (ts, eff)
    if not best:
        return 0.0
    toks = sum(eff for _, eff in best.values())
    earliest = min(ts for ts, _ in best.values())
    if toks == 0:
        return 0.0
    elapsed_min = max(1.0, (now - earliest) / 60.0)
    return toks / elapsed_min


def _parse_iso(s):
    if not s:
        return None
    try:
        from datetime import datetime
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def dash_bar(pct, width):
    """Monitor-style bar: colored fill + red 'danger' remainder."""
    pct = max(0.0, min(100.0, pct))
    filled = min(width, int(round(pct / 100.0 * width)))
    return (
        f"{DIM}[{RESET}{color_for(pct)}{FILLED * filled}{RESET}"
        f"{RED}{EMPTY * (width - filled)}{RESET}{DIM}]{RESET}"
    )


def _human_burn(tpm):
    if tpm >= 1000:
        return f"{tpm/1000:.1f}k/m"
    return f"{tpm:.0f}/m"


def _clock(epoch):
    try:
        return time.strftime("%H:%M", time.localtime(epoch))
    except Exception:
        return "--:--"


def _burn_seg(ratio, burn, width):
    """🔥 burn-bar: fill & color show pace vs the rate that's sustainable to reset.
    Both numbers are trailing averages, not live flow — the label says so."""
    if ratio is None:
        col, fill, tail = GREY, 0.0, ""
    else:
        fill = min(1.0, ratio)
        if ratio >= 1.0:
            col = BRED
        elif ratio >= 0.8:
            col = RED
        elif ratio >= 0.5:
            col = YELLOW
        else:
            col = GREEN
        tail = f" {col}{ratio:.1f}× pace{RESET}"
    n = int(round(fill * width))
    bar = (
        f"{DIM}[{RESET}{col}{FILLED * n}{RESET}"
        f"{GREY}{EMPTY * (width - n)}{RESET}{DIM}]{RESET}"
    )
    burn_txt = f" {ORANGE}{_human_burn(burn)}{RESET}" if burn > 0 else ""
    return f"🔥 {DIM}burn 30m{RESET} {bar}{burn_txt}{tail}"


def render_dashboard(data, history=None):
    """A 3–4 line mini-dashboard for the status area."""
    data = _d(data)
    cols = term_cols()
    now = time.time()
    rate = _d(data.get("rate_limits"))
    five = _d(rate.get("five_hour"))
    seven = _d(rate.get("seven_day"))
    model = _d(data.get("model")).get("display_name") or "Claude"
    cw = _d(data.get("context_window"))
    ctx = cw.get("used_percentage")
    cost = _d(data.get("cost")).get("total_cost_usd")
    burn = session_burn(data.get("transcript_path"))

    # Bar width adapts to terminal: leave room for label + % + reset text, plus
    # whatever columns the rainbow frame will steal from each side.
    bw = max(8, min(34, cols - 30 - BORDER_PAD))

    lines = []

    # Header line: model · ctx (warns when full) · cost
    head = [f"{BOLD}{CYAN}✦ {model}{RESET}"]
    if ctx is not None:
        try:
            cval = float(ctx)
            if cval >= CTX_WARN:
                head.append(f"{BRED}⚠ ctx {cval:.0f}% → /compact{RESET}")
            else:
                head.append(f"{GREY}ctx{RESET} {color_for(cval)}{cval:.0f}%{RESET}")
        except (ValueError, TypeError):
            pass
    if cost is not None:
        try:
            head.append(f"{GREY}💰 ${float(cost):.2f}{RESET}")
        except (ValueError, TypeError):
            pass
    lines.append(f"  {GREY}·{RESET}  ".join(head))

    # Window lines
    def win_line(emoji, label, win):
        pct = win.get("used_percentage")
        if pct is None:
            return None
        try:
            pct = float(pct)
        except (ValueError, TypeError):
            return None
        cd = fmt_countdown(win.get("resets_at"))
        reset_txt = f"  {GREY}⟳ {cd}{RESET}" if cd else ""
        return (
            f"{emoji} {DIM}{label}{RESET} {dash_bar(pct, bw)} "
            f"{color_for(pct)}{pct:5.1f}%{RESET}{reset_txt}"
        )

    five_line = win_line("📊", "5h", five)
    seven_line = win_line("📅", "7d", seven)

    if five_line:
        lines.append(five_line)
    if seven_line:
        lines.append(seven_line)

    if not five_line and not seven_line:
        lines.append(f"{GREY}limits: warming up… (shown after the first response){RESET}")
        return "\n".join(lines)

    # Line 4 — Predicted End + burn-bar (from the real 5h %'s rate of change)
    five_pct = five.get("used_percentage")
    if five_pct is not None:
        try:
            fp = float(five_pct)
        except (ValueError, TypeError):
            fp = None
        if fp is not None:
            pred = predict_5h(history, fp, five.get("resets_at"), now)
            reset_at = five.get("resets_at")
            if pred is None:
                end_seg = f"🏁 {GREY}5h … gathering pace{RESET}"
            elif pred.get("eta") and (not reset_at or pred["eta"] < reset_at - 30):
                mins = (pred["eta"] - now) / 60.0
                ecol = BRED if mins < 30 else (YELLOW if mins < 120 else GREEN)
                end_seg = (
                    f"🏁 {DIM}limit{RESET} {ecol}~{_clock(pred['eta'])}{RESET} "
                    f"{GREY}({fmt_countdown(int(pred['eta']))}){RESET}"
                )
            else:
                end_seg = f"🏁 {GREEN}5h safe ✓ resets first{RESET}"
            ratio = pred.get("ratio") if pred else None
            lines.append(f"{end_seg}  {GREY}·{RESET}  {_burn_seg(ratio, burn, max(6, bw // 2))}")

    return "\n".join(lines)


# ──────────────────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────────────────


def build(data):
    rate = data.get("rate_limits") or {}
    segments = []

    for key in SHOW:
        if key == "model":
            name = (data.get("model") or {}).get("display_name")
            if name:
                segments.append(f"{BOLD}{CYAN}{name}{RESET}")

        elif key == "5h":
            seg = segment_window("5h", rate.get("five_hour"))
            if seg:
                segments.append(seg)

        elif key == "7d":
            seg = segment_window("7d", rate.get("seven_day"))
            if seg:
                segments.append(seg)

        elif key == "ctx":
            cw = data.get("context_window") or {}
            pct = cw.get("used_percentage")
            if pct is not None:
                try:
                    pct = float(pct)
                    segments.append(f"{DIM}ctx{RESET} {fmt_pct(pct)}")
                except (ValueError, TypeError):
                    pass

        elif key == "cost":
            cost = (data.get("cost") or {}).get("total_cost_usd")
            if cost is not None:
                try:
                    segments.append(f"{DIM}${float(cost):.2f}{RESET}")
                except (ValueError, TypeError):
                    pass

    # If we were asked to show limits but Claude Code hasn't populated them yet
    # (no API response in this session), say so instead of silently dropping.
    wants_limits = any(k in SHOW for k in ("5h", "7d"))
    have_limits = bool(rate.get("five_hour") or rate.get("seven_day"))
    if wants_limits and not have_limits:
        # Keep the model segment (if any) and add a gentle hint.
        segments.append(f"{GREY}limits: warming up…{RESET}")

    return SEP.join(segments)


# ──────────────────────────────────────────────────────────────────────────
# Concurrency-safe IO — many Claude sessions run the status line at once, so the
# shared cache + notify files are guarded with an advisory lock and written via
# a per-process temp file. Nothing gets clobbered or half-written.
# ──────────────────────────────────────────────────────────────────────────


def _d(x):
    """Coerce to a dict. Claude Code always sends objects here, but a malformed
    payload (a string/number/list where a dict is expected) must degrade to the
    friendly 'warming up' box, not blank the whole status line."""
    return x if isinstance(x, dict) else {}


def _int(x):
    try:
        return int(x)
    except (ValueError, TypeError):
        return 0


@contextlib.contextmanager
def _file_lock(path):
    """Hold an exclusive lock on `<path>.lock` for the duration of the block.

    A dedicated lock file is used (not the data file) so the lock survives the
    os.replace() that swaps the data file's inode. Degrades to no-op if locking
    is unavailable."""
    fd = None
    try:
        fd = open(path + ".lock", "w")
    except OSError:
        yield
        return
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        fd.close()


def _read_json(path):
    try:
        with open(path) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _atomic_write(path, obj):
    """Write JSON atomically via a per-process temp file (no shared-tmp races).
    Returns True when the data actually landed on disk."""
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w") as fh:
            json.dump(obj, fh)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def write_cache(data):
    """Persist the REAL rate_limits so the standalone monitor can read them, and
    keep a short rolling history of the 5h % so we can project a "predicted end".

    Claude Code only hands rate_limits to the status line (on stdin), so this is
    the one place that sees the authoritative numbers. We reconcile this session's
    snapshot with the shared cache (freshest value per window — see _merge_window)
    so every terminal converges on the same %, then mirror the merged windows to a
    small cache file (atomic write) that claude-monitor.py picks up. Returns
    (history, merged_five, merged_seven): the rolling 5h-% history (newest last) so
    the renderer can compute velocity without a second read, and the reconciled
    windows for the caller to overlay onto the display.
    """
    rate = data.get("rate_limits") or {}
    if not (rate.get("five_hour") or rate.get("seven_day")):
        return [], None, None

    now = int(time.time())

    # Read-modify-write under a lock so concurrent sessions don't drop each other's
    # history samples and so the merge sees a consistent on-disk snapshot.
    with _file_lock(CACHE_PATH):
        existing = _read_json(CACHE_PATH)

        # Reconcile each global window with the cache so a stale idle snapshot can't
        # clobber a fresher one (or vice-versa) — all terminals show one value.
        merged_five = _merge_window(rate.get("five_hour"), existing.get("five_hour"), now)
        merged_seven = _merge_window(rate.get("seven_day"), existing.get("seven_day"), now)

        history = [
            h for h in (existing.get("history") or [])
            if isinstance(h, dict) and isinstance(h.get("t"), (int, float))
        ]
        # Sample the reconciled 5h % at most once per HISTORY_INTERVAL — but only
        # when it's a LIVE window. Gating on LIVE keeps a stale/expired value from
        # being timestamped into the new window and poisoning the velocity estimate.
        last_t = history[-1].get("t", 0) if history else 0
        live5 = merged_five if (isinstance(merged_five, dict)
                                and (_f(merged_five.get("resets_at")) or 0) > now) else None
        m5 = _f((live5 or {}).get("used_percentage"))
        if m5 is not None and (now - last_t) >= HISTORY_INTERVAL:
            history.append({"t": now, "h5": m5})
        history = [h for h in history if now - h.get("t", 0) <= 2400][-300:]

        # Skip the disk write when nothing material changed (idle renders), so the
        # very-frequent status-line path isn't rewriting the file every tick. The
        # merge returns the cached object unchanged on an idle re-render, so the
        # comparison against the on-disk windows is a true no-op then.
        core = (merged_five, merged_seven, history)
        old_core = (existing.get("five_hour"), existing.get("seven_day"), existing.get("history"))
        if core != old_core:
            _atomic_write(CACHE_PATH, {
                "written_at": now,
                "five_hour": merged_five,
                "seven_day": merged_seven,
                "model": (data.get("model") or {}).get("display_name"),
                "history": history,
            })
    return history, merged_five, merged_seven


def predict_5h(history, current_pct, reset_at, now, window=1200):
    """
    Project when the 5-hour window reaches 100%, from the recent rate of change
    of its real percentage. Returns a dict:
        {vel: %/min, eta: epoch|None, ratio: pace-vs-sustainable|None}
    or None when there isn't enough signal yet.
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
    vel = (p1 - p0) / dt_min  # %/min

    # Sustainable pace: the %/min that exactly reaches 100% at reset time.
    mins_to_reset = (reset_at - now) / 60.0 if reset_at and reset_at > now else None
    sustainable = ((100.0 - current_pct) / mins_to_reset) if (mins_to_reset and current_pct < 100) else None
    ratio = (vel / sustainable) if (sustainable and sustainable > 0 and vel > 0) else None

    eta = None
    if vel > 0.02 and current_pct < 100:
        eta = now + ((100.0 - current_pct) / vel) * 60.0
    return {"vel": vel, "eta": eta, "ratio": ratio}


def _drop_pre_reset(pts):
    """A 5h window reset shows up as a big drop in the %. Keep only the samples
    after the most recent such drop so we never measure velocity across a reset."""
    start = 0
    for i in range(1, len(pts)):
        if pts[i]["h5"] < pts[i - 1]["h5"] - 5:  # >5-point drop ⇒ window reset
            start = i
    return pts[start:]


def _notify_gate(state, key, value, threshold, step, cooldown, now,
                 min_gap=120, dwell=60):
    """
    Debounce a single threshold alarm, tracked per `key` in `state` (mutated).
    Fires (returns "fire") when the value first crosses `threshold`, climbs
    another `step` points, or — after `cooldown` seconds — has grown at all
    while still above. Returns "hold"/"rearm" when only the state changed (the
    caller must persist it), None when nothing changed.

    Two guards keep a flapping value (e.g. two concurrent sessions writing
    different numbers into the shared state on every status-line render) from
    becoming an endless popup storm: re-arming requires the value to sit below
    the threshold for `dwell` seconds STRAIGHT, and `min_gap` is a hard floor
    between fires. `last_ts` (time of the last fire) survives the re-arm so
    the floor keeps holding across flips.
    """
    st = state.get(key)
    if not isinstance(st, dict):  # tolerate a corrupted state file
        st = {}
    last_pct = st.get("last_pct", 0)
    last_ts = st.get("last_ts", 0)
    below_since = st.get("below_since")

    if value < threshold:
        if last_pct < threshold:
            return None  # already armed
        if below_since is None:  # start the dwell clock (must persist)
            state[key] = {"last_pct": last_pct, "last_ts": last_ts, "below_since": now}
            return "hold"
        if now - below_since >= dwell:  # stayed low long enough → re-arm
            state[key] = {"last_pct": value, "last_ts": last_ts}
            return "rearm"
        return None

    changed = False
    if below_since is not None:  # bounced back above before re-arming
        if now - below_since >= dwell:
            # No renders happened while it sat low (idle gap) — it WAS low for
            # the full dwell, so treat the alarm as re-armed.
            last_pct = 0
        state[key] = st = {"last_pct": last_pct, "last_ts": last_ts}
        changed = True

    crossed = last_pct < threshold
    grew = value >= last_pct + step
    reminder = (now - last_ts) > cooldown and value > last_pct
    if not (crossed or grew or reminder):
        return "hold" if changed else None
    if (now - last_ts) < min_gap:
        # Within the floor: swallow the popup but record the level (must
        # persist), so the value can't ride `crossed`/`grew` into a fire the
        # moment the floor expires.
        state[key] = {"last_pct": max(last_pct, value), "last_ts": last_ts}
        return "hold"
    state[key] = {"last_pct": value, "last_ts": now}
    return "fire"


def _f(x):
    try:
        return float(x)
    except (ValueError, TypeError):
        return None


# ──────────────────────────────────────────────────────────────────────────
# Cross-session reconciliation
#
# Claude Code hands each session the rate_limits captured at THAT session's last
# API response — a per-session snapshot of an account-WIDE counter. Two terminals
# whose last responses landed at different moments therefore hold different 5h/7d
# %s for the same global window, so rendering each session's own snapshot made
# concurrent terminals disagree. These helpers merge a session's snapshot with the
# shared cache so every terminal converges on the single freshest value per window.
# ──────────────────────────────────────────────────────────────────────────

# Quantize resets_at into coarse buckets. A window's reset instant is fixed, so two
# snapshots of the same window share a bucket (absorbing any sub-bucket server/clock
# jitter), while a real window flip (5h / 7d away) lands in another bucket and is
# recognised as a newer generation. 30 min sits well below the 5h gap between
# adjacent windows and well above any plausible per-response timestamp jitter.
GEN_BUCKET = 1800


def _decay_if_expired(win, now):
    """A window whose resets_at has already passed is OVER: its % describes the
    previous window and must never pin the display. Collapse it to the same
    'warming' form _expire_stale_windows produces, so a flipped cache entry decays
    to 0% rather than freezing at its pre-reset peak."""
    if not isinstance(win, dict):
        return win
    r = _f(win.get("resets_at"))
    if r is not None and r <= now:
        return {"used_percentage": 0.0, "resets_at": None}
    return win


def freshness_key(win, now):
    """Total order over two snapshots of ONE global window; higher == more current:
        (rank, generation, used_percentage)
    rank 1 = LIVE (resets_at strictly in the future, a real current-window reading);
    rank 0 = warming/unknown (no resets_at). A LIVE snapshot always beats a non-live
    one. Within the same generation the higher % wins — the account-wide counter only
    grows within a fixed window, so the larger reading is the later one, and picking
    it (not "whoever wrote last") is what stops the cross-session flap. Never raises;
    returns the lowest possible key for any malformed input."""
    if not isinstance(win, dict):
        return (-1.0, float("-inf"), float("-inf"))
    pct = _f(win.get("used_percentage"))
    if pct is None:
        return (-1.0, float("-inf"), float("-inf"))
    r = _f(win.get("resets_at"))
    live = r is not None and r > now
    rank = 1.0 if live else 0.0
    gen = (r // GEN_BUCKET) if live else float("-inf")
    return (rank, gen, pct)


def _merge_window(incoming, existing, now):
    """Pick the freshest of this session's snapshot vs the cached one, for a single
    global window. Expired windows on either side decay to 'warming' first, so a
    stale pre-reset value can never outrank a freshly-reset one. Same policy for 5h
    and 7d: both are fixed windows whose counter only climbs until reset, so the
    higher reading wins (max never flaps and errs conservative-high on a limit). Pure
    and never raises; returns a dict, or None when neither side is usable."""
    incoming = _decay_if_expired(incoming, now)
    existing = _decay_if_expired(existing, now)
    if not isinstance(incoming, dict):
        return existing if isinstance(existing, dict) else None
    if not isinstance(existing, dict):
        return incoming
    ki = freshness_key(incoming, now)
    ke = freshness_key(existing, now)
    if ki[0] == ke[0] and ki[1] == ke[1]:
        # Same window (or both warming): keep the higher %, and on an exact tie keep
        # the cached object so an idle re-render stays a no-op (skip-write below).
        return incoming if ki[2] > ke[2] else existing
    return incoming if ki > ke else existing


def _expire_stale_windows(data, now=None):
    """
    Claude Code hands the status line the rate_limits captured at the session's
    LAST API response. A session left idle across a window reset keeps reporting
    the previous window — e.g. "16% ⟳ now" forever. A resets_at in the past
    means that window is over: the fresh window starts at 0% and its reset time
    is unknown until the next response, so rewrite the window accordingly
    (mutates `data` in place, before caching/notifying/rendering).

    Called twice per render: first on this session's own stdin snapshot (so a
    stale window can't feed the cross-session merge), then again on the merged
    windows overlaid in main() — the merge can hand back a past-reset value when
    every session is idle across a reset, and the render path has no past-reset
    guard of its own, so this is what keeps the display (and the monitor) on a
    clean 0% instead of a stale "95% ⟳ now". resets_at:None marks the rewritten
    window as 'warming' so freshness_key ranks it below any LIVE sibling.
    """
    rate = data.get("rate_limits")
    if not isinstance(rate, dict):
        return
    if now is None:
        now = time.time()
    for key in ("five_hour", "seven_day"):
        win = rate.get(key)
        if not isinstance(win, dict):
            continue
        resets_at = _f(win.get("resets_at"))
        if resets_at and resets_at <= now and _f(win.get("used_percentage")) is not None:
            rate[key] = {"used_percentage": 0.0, "resets_at": None}


def maybe_notify(data):
    """Fire debounced macOS popups for a full context window and for near-limit
    5h / 7d usage. The read-decide-write of the shared debounce state runs under a
    lock so two concurrent sessions crossing a threshold can't both fire."""
    if not NOTIFY:
        return
    now = time.time()
    to_fire = []  # popups decided inside the lock, fired after releasing it

    with _file_lock(NOTIFY_PATH):
        state = _read_json(NOTIFY_PATH)
        dirty = False

        # 1) Context window filling up → suggest /compact or /clear.
        # Keyed per session: each session has its own context, and tracking
        # them under one shared key makes concurrent sessions overwrite each
        # other's debounce state on every render.
        ctx = _f((data.get("context_window") or {}).get("used_percentage"))
        if ctx is not None:
            sid = str(data.get("session_id") or "")[:8]
            res = _notify_gate(state, f"ctx:{sid}" if sid else "ctx", ctx, CTX_WARN, 7, 600, now)
            if res:
                dirty = True
            if res == "fire":
                to_fire.append((
                    f"Context {ctx:.0f}% full — run /compact or /clear to free it up",
                    "Claude · context filling", "Submarine"))

        # 2) Near the 5h / 7d usage limit → urgent alert with a louder sound.
        rate = data.get("rate_limits") or {}
        for key, win, label in (("limit5h", rate.get("five_hour"), "5-hour"),
                                ("limit7d", rate.get("seven_day"), "weekly")):
            if not isinstance(win, dict):
                continue
            pct = _f(win.get("used_percentage"))
            if pct is None:
                continue
            # A resets_at in the past means this session hasn't had an API
            # response since the window reset — its % describes the PREVIOUS
            # window. Alerting on it (alongside fresh sessions reporting the
            # new window) is what caused the post-reset popup storm.
            resets_at = _f(win.get("resets_at"))
            if resets_at and resets_at <= now:
                continue
            res = _notify_gate(state, key, pct, LIMIT_WARN, 4, 600, now)
            if res:
                dirty = True
            if res == "fire":
                cd = fmt_countdown(win.get("resets_at"))
                extra = f" — resets in {cd}" if cd else ""
                to_fire.append((
                    f"{label} limit {pct:.0f}% used{extra}. Wrap up or switch model.",
                    "Claude · limit almost reached", "Sosumi"))

        # Prune per-session ctx entries from long-gone sessions (and the legacy
        # shared "ctx" key) so the state file doesn't grow forever.
        for k in [k for k in state if k == "ctx" or k.startswith("ctx:")]:
            ent = state[k] if isinstance(state[k], dict) else {}
            ref = max(_f(ent.get("last_ts")) or 0, _f(ent.get("below_since")) or 0)
            if now - ref > 7 * 86400:
                del state[k]
                dirty = True

        if dirty and not _atomic_write(NOTIFY_PATH, state):
            # Couldn't persist the debounce state — firing anyway would repeat
            # the same popup on every render (the storm this state prevents).
            to_fire = []

    for msg, title, sound in to_fire:
        _popup(msg, title, sound)


def _osa(s):
    """Escape a string for embedding in an AppleScript double-quoted literal."""
    return str(s).replace("\\", "\\\\").replace('"', '\\"')


def _popup(message, title, sound="Submarine"):
    """Fire-and-forget OS notification. macOS via osascript; never blocks/raises."""
    import subprocess
    try:
        msg = _osa(message)
        ttl = _osa(title)
        snd = _osa(sound)
        if sys.platform == "darwin":
            subprocess.Popen(
                ["osascript", "-e",
                 f'display notification "{msg}" with title "{ttl}" sound name "{snd}"'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        else:
            # Linux best-effort
            subprocess.Popen(
                ["notify-send", title, message],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
    except Exception:
        pass


def main():
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):  # non-object JSON (null, list, scalar)
        data = {}

    try:
        _expire_stale_windows(data)
    except Exception:
        pass

    history, merged_five, merged_seven = [], None, None
    try:
        history, merged_five, merged_seven = write_cache(data)
    except Exception:
        history, merged_five, merged_seven = [], None, None

    # Overlay the cross-session reconciled windows so the display — and the notify
    # below — act on the account-wide freshest value, not this terminal's own stale
    # snapshot. Only the two global windows are overlaid; per-session fields (model,
    # context, cost, burn) stay local. Re-expire afterward: the merge can still hand
    # back a past-reset value when every session is idle across a reset, and the
    # render path has no past-reset guard of its own.
    try:
        rl = data.get("rate_limits")
        if isinstance(rl, dict):
            if merged_five is not None:
                rl["five_hour"] = merged_five
            if merged_seven is not None:
                rl["seven_day"] = merged_seven
            _expire_stale_windows(data)
    except Exception:
        pass

    try:
        maybe_notify(data)
    except Exception:
        pass

    try:
        if STYLE == "dashboard":
            line = render_dashboard(data, history)
            phase = (time.time() / BORDER_SPEED) if (RAINBOW and BORDER_ANIM) else 0.0
            line = rainbow_box(line, phase)
        else:
            line = build(data)
    except Exception:
        # The status line must never crash the render; fall back quietly.
        line = ""

    sys.stdout.write(line + "\n")


if __name__ == "__main__":
    main()
