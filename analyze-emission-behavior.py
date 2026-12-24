#!/usr/bin/env python3
"""
Emission-versus-behavior evaluator: does body-state injection shift behavior?

Joins soma-log.jsonl (every [system-state] line Soma emitted, with flags and
src) against Claude Code session transcripts (~/.claude/projects/**/*.jsonl)
and measures, for each emission, what the agent did in the response window
that followed:

  acknowledged  the assistant's text mentions the flagged condition
  acted         a subsequent tool call plausibly investigates or responds
                to the flagged condition (flag-specific command patterns)
  latency       tool calls issued before the first acknowledgment/action

Flagged emissions are compared against the control population: healthy
always-mode emissions (empty flag set), which inject a line of identical
shape carrying no notable condition. For each flag the control windows are
scored with that flag's own vocabulary, so the two rates differ only in
whether the line carried the flag. That difference is the behavior shift
attributable to the flag, which is the falsifiable test of whether the
orienting mechanism generalizes off the time axis (the sibling Kairos
project documents the temporal version). Without healthy controls in the log
(pressure mode writes none) there is no comparison, and the report says so.

Vocabulary matches on word boundaries: "download" is not LOAD. A flag in
EXCLUDED_FLAGS, or one this script does not know, is counted but not scored.

Only activity of the session a line was said to counts. Emission records
carry the session id ("sid") since 0.12.1; older ones cannot be attributed
and are left out of the comparison. A response window runs to the next prompt
somebody typed: tool results, hook and system text, notifications and command
output are stored as "user" entries too and do not close it. Rotated logs (<log>.1 to .N) are read too.

Privacy: reads transcripts in place, writes nothing but aggregate counts
to stdout. No prompt or response text leaves the process.

Usage:
  ./analyze-emission-behavior.py
  ./analyze-emission-behavior.py --log /path/soma-log.jsonl --since 2026-06-01
  ./analyze-emission-behavior.py --window 600 --json
"""

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path


DEFAULT_LOG = Path(
    os.environ.get("SOMA_STATE_DIR")
    or os.environ.get("CLAUDE_KIT_STATE_DIR", str(Path.home() / ".claude" / "state"))
) / "soma-log.jsonl"
DEFAULT_TRANSCRIPTS = Path.home() / ".claude" / "projects"

CONTROL = "<healthy-control>"

# What counts as "talking about" each flagged condition: whole words, any case.
FLAG_KEYWORDS = {
    "HOT": ("temp", "temps", "temperature", "temperatures", "thermal", "°c", "degc", "overheat", "overheating",
            "throttling", "cooling"),
    "LOW_MEM": ("memory", "ram", "avail"),
    "SWAP": ("swap", "swapping", "swapped"),
    "DRAIN": ("drain", "draining", "memory", "leak", "leaking"),
    "GROW": ("grow", "grows", "growing", "growth", "leak", "leaking", "rss"),
    "TOP": ("rss", "process", "memory"),
    "SELF": ("own process", "own processes", "own memory", "process tree"),
    "STRAIN": ("psi", "stall", "stalls", "stalled", "pressure", "strain"),
    "LOAD": ("load", "loaded", "overloaded"),
    "STEAL": ("steal", "hypervisor", "oversold"),
    "DISK": ("disk", "full", "space"),
    "FILL": ("fill", "filling", "fills", "full", "disk"),
    "OOM": ("oom", "oom-kill", "killed", "out of memory"),
    "ECC": ("ecc", "edac", "dimm", "memory error", "memory errors"),
    "RAID": ("raid", "degraded", "mdadm", "mirror"),
    "NUMB": ("mount", "mounts", "unresponsive", "hung", "numb"),
    "STALE": ("mount", "mounts", "unresponsive", "hung", "stale"),
    "SVC": ("service", "services", "down", "systemctl"),
    "PKG": ("apt", "dpkg", "package manager", "unattended-upgrades", "unattended-upgrade"),
    "CTX": ("context", "context window", "compact", "compaction"),
    "QUOTA": ("quota", "rate limit", "rate limits", "usage limit"),
    "COMPACT": ("compaction", "compacted", "dropped"),
    "PEER": ("peer", "peers", "another session", "other session", "other sessions", "parallel session"),
    "HEAD": ("head", "branch", "checkout", "checked out"),
}

# Bash command words that count as investigating each condition. A flag without an entry
# (CTX, QUOTA: the response is to work differently) has no act rate.
FLAG_ACTIONS = {
    "HOT": ("sensors", "smartctl", "hwmon", "nvme smart-log"),
    "LOW_MEM": ("free", "ps", "smem", "meminfo"),
    "SWAP": ("free", "swapon", "vmstat"),
    "DRAIN": ("free", "ps", "meminfo"),
    "GROW": ("ps", "pmap", "smaps", "rss"),
    "TOP": ("ps", "top", "pmap"),
    "SELF": ("ps", "pstree"),
    "STRAIN": ("pressure", "iostat", "vmstat", "uptime", "ps"),
    "LOAD": ("uptime", "ps", "iostat"),
    "STEAL": ("vmstat", "mpstat", "top", "/proc/stat"),
    "DISK": ("df", "du", "ncdu"),
    "FILL": ("df", "du", "ncdu"),
    "OOM": ("dmesg", "journalctl", "vmstat", "oom"),
    "ECC": ("edac", "dmesg", "journalctl"),
    "RAID": ("mdstat", "mdadm"),
    "NUMB": ("mount", "umount", "wg", "findmnt", "stat"),
    "STALE": ("mount", "umount", "wg", "findmnt", "stat"),
    "SVC": ("systemctl", "journalctl"),
    "PKG": ("ps", "pgrep", "fuser", "lsof", "systemctl"),
    "COMPACT": ("soma-compact",),
    "PEER": ("git status", "git worktree", "ps", "pgrep"),
    "HEAD": ("git status", "git branch", "git log", "git reflog", "git rev-parse"),
}

# Emitted flags that are not scored, each with the reason the report prints.
EXCLUDED_FLAGS = {
    "MODEL": "a model change calls for no response, and naming a model is everyday talk",
}


def compile_words(words):
    """One pattern matching any of words as whole words; None for no words. A word that starts or
    ends in a non-word character (the degree sign) has no boundary on that side."""
    if not words:
        return None
    return re.compile("|".join(
        (r"(?<!\w)" if re.match(r"\w", w) else "") + re.escape(w) + (r"(?!\w)" if re.search(r"\w\Z", w) else "")
        for w in words), re.IGNORECASE)


KEYWORD_RE = {f: compile_words(w) for f, w in FLAG_KEYWORDS.items()}
ACTION_RE = {f: compile_words(w) for f, w in FLAG_ACTIONS.items()}


def parse_ts(raw):
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return None


def log_generations(path: Path) -> list:
    """The log and its rotated generations, oldest first."""
    old = [p for p in path.parent.glob(path.name + ".*") if p.name[len(path.name) + 1:].isdigit()]
    return sorted(old, key=lambda p: -int(p.name[len(path.name) + 1:])) + ([path] if path.exists() else [])


def load_emissions(path: Path, since) -> list:
    out = []
    for part in log_generations(path):
        with open(part, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                ts = parse_ts(rec.get("ts") or "")
                if ts is None or (since and ts < since):
                    continue
                out.append({"ts": ts, "flags": rec.get("flags") or [], "src": rec.get("src", "state"),
                            "sid": rec.get("sid")})
    return out


# How text the harness wrote into a "user" entry begins, for entries that carry no origin.
HARNESS_TEXT = ("<task-notification>", "<system-reminder>", "<local-command-", "<command-name>",
                "<bash-", "[Request interrupted")

# The prompt a line was said with can be stamped a moment after the line itself.
OWN_PROMPT_S = 5


def is_typed_prompt(rec: dict) -> bool:
    """Whether a transcript entry is a prompt somebody typed, not a tool result, a meta or hook
    entry, a compaction summary, a subagent's entry or the output of a local command. A prompt
    typed while the agent works is stored as a queued_command attachment, not as a "user" entry."""
    if rec.get("type") == "attachment":
        queued = rec.get("attachment")
        if not isinstance(queued, dict) or queued.get("type") != "queued_command" \
                or queued.get("commandMode") != "prompt":
            return False
        rec = {"isSidechain": rec.get("isSidechain"), "isMeta": rec.get("isMeta") or queued.get("isMeta"),
               "origin": queued.get("origin"), "message": {"content": queued.get("prompt")}}
    if any(rec.get(k) for k in ("isSidechain", "isMeta", "isCompactSummary", "isVisibleInTranscriptOnly",
                                "toolUseResult")):
        return False
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
    if not blocks or any(b.get("type") == "tool_result" for b in blocks):
        return False
    origin = rec.get("origin")
    if isinstance(origin, dict) and origin.get("kind"):
        return origin["kind"] == "human"
    text = " ".join(b.get("text") or "" for b in blocks if b.get("type") == "text")
    return not text.lstrip().startswith(HARNESS_TEXT)


def iter_transcript_events(root: Path, lo, hi):
    """Yield (ts, role, text, bash_commands, session id) for events inside [lo, hi].

    Only opens transcript files whose mtime falls at or after lo, which
    bounds IO on large histories. Tolerant of shape drift: anything without
    a parseable timestamp or role is skipped, and so is a subagent's entry (the
    line was said to the main agent) and a user entry nobody typed.
    """
    if not root.exists():
        return
    lo_epoch = lo.timestamp() - 3600  # slack for clock skew between event ts and file mtime
    for path in root.glob("*/*.jsonl"):
        try:
            if path.stat().st_mtime < lo_epoch:
                continue
        except OSError:
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    ts = parse_ts(rec.get("timestamp") or "")
                    if ts is None or ts < lo or ts > hi:
                        continue
                    role = rec.get("type") or (rec.get("message") or {}).get("role") or ""
                    if role == "attachment":
                        role = "user"
                    if role not in ("user", "assistant") or rec.get("isSidechain"):
                        continue
                    if role == "user" and not is_typed_prompt(rec):
                        continue
                    text_parts, commands = [], []
                    content = (rec.get("message") or {}).get("content")
                    if isinstance(content, str):
                        text_parts.append(content)
                    elif isinstance(content, list):
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            if block.get("type") == "text":
                                text_parts.append(block.get("text") or "")
                            elif block.get("type") == "tool_use":
                                inp = block.get("input") or {}
                                cmd = inp.get("command") if isinstance(inp, dict) else ""
                                commands.append((block.get("name") or "") + " " + (cmd or ""))
                    yield (ts, role, " ".join(text_parts), commands, rec.get("sessionId") or path.stem)
        except OSError:
            continue


def score(window: list, flag: str) -> tuple:
    """(acknowledged, acted, latency or None) of one response window, in flag's vocabulary."""
    keywords, actions = KEYWORD_RE.get(flag), ACTION_RE.get(flag)
    ack = act = False
    tool_calls_seen, latency = 0, None
    for _, role, text, commands, _ in window:
        tool_calls_seen += len(commands)
        if not ack and keywords and role == "assistant" and keywords.search(text):
            ack, latency = True, latency if latency is not None else tool_calls_seen
        if not act and actions and any(actions.search(c) for c in commands):
            act, latency = True, latency if latency is not None else tool_calls_seen - 1
    return ack, act, None if latency is None else max(0, latency)


def evaluate(emissions: list, transcripts: Path, window_s: int) -> dict:
    """Per flag class: ack/act/latency aggregates, with the healthy control's ack/act counts in the
    same vocabulary under "control". The control population itself is CONTROL. Emissions without a
    session id are ignored."""
    emissions = [e for e in emissions if e.get("sid")]
    if not emissions:
        return {}
    own = timedelta(seconds=OWN_PROMPT_S)
    lo = min(e["ts"] for e in emissions) - own
    hi = max(e["ts"] for e in emissions) + timedelta(seconds=window_s)
    sids = {e["sid"] for e in emissions}
    by_session = defaultdict(list)
    for event in iter_transcript_events(transcripts, lo, hi):
        if event[4] in sids:
            by_session[event[4]].append(event)
    for events in by_session.values():
        events.sort(key=lambda event: event[0])

    stats = defaultdict(lambda: {"emissions": 0, "acknowledged": 0, "acted": 0,
                                 "latencies": [], "windows_with_activity": 0})
    controls = []
    for em in emissions:
        end = em["ts"] + timedelta(seconds=window_s)
        window = []
        own_prompt_due = em["src"] == "state"
        for event in by_session.get(em["sid"], ()):
            if event[0] <= em["ts"]:
                if event[1] == "user" and event[0] >= em["ts"] - own:
                    own_prompt_due = False
                continue
            if event[0] > end:
                break
            if event[1] == "user":
                if own_prompt_due and not window and event[0] <= em["ts"] + own:
                    own_prompt_due = False
                    continue
                break
            window.append(event)
        if not em["flags"]:
            controls.append(window)
        for cls in em["flags"] or [CONTROL]:
            s = stats[cls]
            s["emissions"] += 1
            if window:
                s["windows_with_activity"] += 1
            ack, act, latency = score(window, cls)
            s["acknowledged"] += ack
            s["acted"] += act
            if latency is not None:
                s["latencies"].append(latency)
    for cls, s in stats.items():
        if cls in FLAG_KEYWORDS:
            scored = [score(w, cls) for w in controls]
            s["control"] = {"emissions": len(controls), "acknowledged": sum(x[0] for x in scored),
                            "acted": sum(x[1] for x in scored)}
    return dict(stats)


def _rate(count: int, total: int) -> str:
    return f"{count / total * 100:.1f}%" if total else "-"


def render(stats: dict) -> str:
    if not stats:
        return "no emissions to evaluate"
    out = [f"  {'class':12s} {'emitted':>8s} {'active-win':>10s} {'ack%':>7s} {'ctl-ack%':>9s} {'act%':>7s} "
           f"{'ctl-act%':>9s} {'med-latency':>12s}"]
    out.append("  " + "-" * 80)
    for cls in sorted(c for c in stats if c in FLAG_KEYWORDS):
        s, ctl = stats[cls], stats[cls]["control"]
        n, acts = s["emissions"], cls in FLAG_ACTIONS
        lat = sorted(s["latencies"])
        out.append(f"  {cls:12s} {n:>8d} {s['windows_with_activity']:>10d} {_rate(s['acknowledged'], n):>7s} "
                   f"{_rate(ctl['acknowledged'], ctl['emissions']):>9s} {_rate(s['acted'], n) if acts else '-':>7s} "
                   f"{_rate(ctl['acted'], ctl['emissions']) if acts else '-':>9s} "
                   f"{str(lat[len(lat) // 2]) if lat else '-':>12s}")
    for cls in sorted(c for c in stats if c not in FLAG_KEYWORDS and c != CONTROL):
        out.append(f"  {cls}: {stats[cls]['emissions']} emitted, not scored: "
                   f"{EXCLUDED_FLAGS.get(cls, 'no vocabulary for this flag')}")
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    parser.add_argument("--transcripts", type=Path, default=DEFAULT_TRANSCRIPTS)
    parser.add_argument("--since", type=str, default=None)
    parser.add_argument("--window", type=int, default=600, help="response window seconds")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    since = None
    if args.since:
        since = parse_ts(args.since if "T" in args.since else args.since + "T00:00:00+00:00")
        if since is None:
            print(f"invalid --since: {args.since}", file=sys.stderr)
            return 2

    emissions = load_emissions(args.log, since)
    if not emissions:
        print(f"no emissions in {args.log}", file=sys.stderr)
        return 0
    unattributed = sum(1 for e in emissions if not e["sid"])
    stats = evaluate(emissions, args.transcripts, args.window)

    if args.json:
        printable = {
            cls: {**s, "latencies": sorted(s["latencies"])} for cls, s in stats.items()
        }
        print(json.dumps({"log": str(args.log), "emissions": len(emissions),
                          "without_session": unattributed,
                          "window_s": args.window, "classes": printable}, indent=2, default=str))
        return 0

    flagged = sum(s["emissions"] for c, s in stats.items() if c != CONTROL)
    control = stats.get(CONTROL, {}).get("emissions", 0)
    print(f"log: {args.log}")
    print(f"emissions: {len(emissions)} ({flagged} flag-class observations, {control} healthy controls, "
          f"{unattributed} without a session id left out)")
    print(f"response window: {args.window}s, closes at the next typed prompt\n")
    print(render(stats))
    if control:
        print("\nack% vs ctl-ack% and act% vs ctl-act% (same vocabulary, healthy lines) is the behavior-shift signal.")
    else:
        print("\nno healthy control emissions (SOMA_MODE=always writes them): these rates show no behavior shift.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
