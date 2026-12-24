"""
Shared system-state primitives for soma hooks.

Soma is the body axis of the self-grounding triad (Soma=body, Kairos=time,
Mnemos=memory). It answers "what physical state is the host in?" the way
Kairos answers "when am I?". Pure proprioception: read /proc, gate on
notable conditions, inject one orienting line. It senses, it never acts.

Single source of truth for: /proc parsing, top-RSS discovery, disk and
service probing, threshold gating, one-line rendering. Pure stdlib.

Used by:
  - soma-state.py (emits [system-state] summary line on UserPromptSubmit)
  - soma-pulse.py (emits on flag transitions on PostToolUse)
  - future evaluators that replay the emission log

Design rules (mirrors the sibling Kairos):
  - never raise into the hook; degrade to a partial reading or silence
  - default-quiet: in pressure mode, emit ONLY when something crosses a
    threshold. A healthy box stays silent. This is the deliberate fix for
    the noise that craters a chatty advisory layer's usefulness.
  - orient, do not decide: the line states the body's condition, nothing
    about what to do with it.
"""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    from soma_ctx import context_segment, state_dir as _ctx_state_dir
except Exception:  # missing, broken or older soma_ctx.py: degrade to the 0.9.2 line, never crash a hook
    def context_segment(hook_input, sdir=None, now=None):
        return None, False

    def _ctx_state_dir(override=None):
        return (override or os.environ.get("SOMA_STATE_DIR") or os.environ.get("CLAUDE_KIT_STATE_DIR")
                or os.path.join(os.path.expanduser("~"), ".claude", "state"))

# The per-session store (0.10.1) is imported separately: an older or broken soma_ctx.py
# keeps the context segment and only costs the pulse its per-session delivery.
try:
    from soma_ctx import safe_id as _safe_id, read_session_json as _read_session, write_session_json as _write_session
except Exception:
    def _safe_id(session_id):
        return None

    def _read_session(subdir, sid, sdir=None):
        return None

    def _write_session(subdir, sid, doc, sdir=None, now=None):
        return False

# Printing and file helpers (0.12.1), same guard: with an older soma_ctx.py outside text is reduced
# to plain ASCII, and files are still created owner-only.
try:
    from soma_ctx import clean_text, private_dir, private_opener
except Exception:
    def clean_text(value, cap):
        return "".join(c if c.isascii() and (c.isalnum() or c in " ._/:@+-") else "?" for c in str(value))[:cap]

    def private_dir(d, sdir=None):
        os.makedirs(d, mode=0o700, exist_ok=True)

    def private_opener(path, flags):
        return os.open(path, flags, 0o600)

# Compaction awareness (0.11.0), same guard: without soma_compact.py (or with a broken
# one) the line is the plain one and no notice is ever announced.
try:
    from soma_compact import take_notice as _take_compact_notice
except Exception:
    def _take_compact_notice(sid, sdir=None, now=None):
        return None

try:
    from soma_compact import prune as _prune_compact
except Exception:
    def _prune_compact(sdir=None, now=None):
        return None

# Rates and session facts (0.12.0), same guard: with the 0.10/0.11 soma_ctx.py the context
# segment is the level alone, nothing is projected and no model change is announced.
try:
    from soma_ctx import context_reading
except Exception:
    def context_reading(hook_input, sdir=None, now=None):
        seg, high = context_segment(hook_input, sdir, now)
        return {"seg": seg, "high": high, "quota": False}

try:
    from soma_ctx import take_model_notice as _take_model_notice
except Exception:
    def _take_model_notice(sid, sdir=None, now=None):
        return None

# Workspace senses (0.12.0 part B), same guard: without soma_work.py the line is the plain one.
try:
    from soma_work import work_reading
except Exception:
    def work_reading(hook_input, table, proc_root="/proc", sdir=None, now=None, pulse=False, self_pid=None,
                     net=None):
        return {"segs": [], "force": False, "flags": set()}

try:
    from soma_work import crosses
except Exception:
    def crosses(path, net=()):
        return bool(net)

# Host preconditions (0.12.0 part C), same guard: without soma_host.py the line is the plain one.
try:
    from soma_host import host_reading
except Exception:
    def host_reading(proc_root, table, record, now, stamps=None, stamp=None, reread=None):
        return {"stale": [], "record": {}, "stamps": {}, "net": [], "pkg": None, "reboot": False}

# Probes that can hang (0.12.1), same guard: without them no mount is known to be a network one.
try:
    from soma_host import bounded_calls, probe_stuck, risky_mounts
except Exception:
    def bounded_calls(paths, fn, timeout_s):
        return {}, []

    def probe_stuck(table, path, proc_root="/proc"):
        return False

    def risky_mounts(proc_root="/proc"):
        return []

PULSE_SUBDIR = "soma-pulse"
PATH_SHOWN, COMM_SHOWN = 80, 15
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_KEEP = 3  # rotated generations beside the live log

PAGE_KB = (os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096) / 1024


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def thresholds() -> dict:
    """Gate thresholds, all SOMA_* env-overridable. Tuned for a 64G box."""
    return {
        "mem_avail_pct": _env_float("SOMA_MEM_AVAIL_PCT", 15.0),   # free RAM floor
        "swap_mb": _env_int("SOMA_SWAP_MB", 256),                  # swap-in-use ceiling
        "disk_pct": _env_float("SOMA_DISK_PCT", 85.0),             # mount-full ceiling
        "load_ratio": _env_float("SOMA_LOAD_RATIO", 1.0),          # load1 / cores ceiling
        "top_rss_pct": _env_float("SOMA_TOP_RSS_PCT", 25.0),       # single-process RAM share worth noting; 0 disables
        "temp_cpu": _env_float("SOMA_TEMP_CPU", 85.0),             # degC ceilings per sensor class; 0 disables a class
        "temp_disk": _env_float("SOMA_TEMP_DISK", 70.0),
        "temp_gpu": _env_float("SOMA_TEMP_GPU", 90.0),
        "temp_ram": _env_float("SOMA_TEMP_RAM", 80.0),             # JEDEC normal range tops at 85
        "temp_board": _env_float("SOMA_TEMP_BOARD", 90.0),         # PCH/chipset zones; Intel limits sit near 100
        "temp_wifi": _env_float("SOMA_TEMP_WIFI", 80.0),           # iwlwifi self-throttles in the low 80s
        "temp_acpi": _env_float("SOMA_TEMP_ACPI", 90.0),           # catch-all ACPI thermal zone
        "psi_pct": _env_float("SOMA_PSI_PCT", 25.0),               # PSI some/avg10 stall-share ceiling; 0 disables
        "mem_tte_h": _env_float("SOMA_MEM_TTE_H", 2.0),            # flag drain when RAM empties within this many hours
        "disk_ttf_h": _env_float("SOMA_DISK_TTF_H", 24.0),         # flag fill when a mount fills within this many hours
        "top_growth_gbh": _env_float("SOMA_TOP_GROWTH_GBH", 0.5),  # flag top-process growth above this GB/h; 0 disables
        "self_rss_pct": _env_float("SOMA_SELF_RSS_PCT", 40.0),     # own-process-tree RAM share ceiling; 0 disables
        "steal_pct": _env_float("SOMA_STEAL_PCT", 10.0),           # hypervisor steal-share ceiling; 0 disables
    }


def parse_meminfo(text: str) -> dict:
    """/proc/meminfo -> {MemTotal, MemAvailable, SwapTotal, SwapFree} in kB."""
    out = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
            try:
                out[key] = int(rest.strip().split()[0])
            except (IndexError, ValueError):
                continue
    return out


def parse_loadavg(text: str) -> tuple | None:
    parts = text.split()
    try:
        return (float(parts[0]), float(parts[1]), float(parts[2]))
    except (IndexError, ValueError):
        return None


MAPPED_NOTE_MIN_KB = 256 * 1024
SHMEM_LOOK_KB = 16 * 1024  # a shared part smaller than this is not worth a second read per pid


def _statm_kb(entry: Path) -> tuple:
    """(rss_kb, anon_kb) for one pid from statm, a single read.

    Field 2 is resident pages, field 3 the file-backed plus the shmem share of
    them. File pages are page cache the kernel reclaims on demand; a torrent
    client seeding 15G of mmap'd files sits at 15G resident and ~0.2G held.
    Shmem (tmpfs, shm segments) can only be swapped, so it counts as held:
    statm cannot tell the two apart, /proc/<pid>/status can (RssShmem), and is
    read only when the shared part is big enough to matter.
    """
    fields = (entry / "statm").read_text().split()
    resident, shared = int(fields[1]), int(fields[2])
    held = max(0, int((resident - shared) * PAGE_KB))
    if shared * PAGE_KB >= SHMEM_LOOK_KB:
        held += _shmem_kb(entry)
    return int(resident * PAGE_KB), held


def _shmem_kb(entry: Path) -> int:
    """RssShmem of one pid, 0 when the kernel does not say."""
    try:
        return int((entry / "status").read_bytes().split(b"\nRssShmem:", 1)[1].split(None, 1)[0])
    except (OSError, IndexError, ValueError):
        return 0


def _anon_kb(entry: dict) -> int:
    """Memory a top/self entry holds (anonymous plus shmem); resident for entries recorded before
    anon existed."""
    return entry.get("anon_kb", entry.get("rss_kb", 0))


def proc_table(proc_root: str = "/proc") -> dict:
    """The one /proc walk per hook run: pid -> {ppid, comm, state, start, rss_kb, anon_kb}.

    statm is required (memory); stat is optional (a pid without it has ppid,
    state and start None and its comm from the comm file). Races (a pid exiting
    mid-scan) are skipped. Empty dict when /proc cannot be listed."""
    table = {}
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return table
    for name in entries:
        if not name.isdigit():
            continue
        base = os.path.join(proc_root, name)
        try:
            rss_kb, anon_kb = _statm_kb(Path(base))
        except (OSError, IndexError, ValueError):
            continue
        e = {"ppid": None, "comm": None, "state": None, "start": None, "rss_kb": rss_kb, "anon_kb": anon_kb}
        try:
            # a name is cut at 15 bytes, possibly inside a character
            with open(os.path.join(base, "stat"), "rb") as f:
                stat = f.read().decode("utf-8", "replace")
            e["comm"] = stat[stat.index("(") + 1:stat.rindex(")")]
            rest = stat[stat.rindex(")") + 1:].split()
            e["state"], e["ppid"] = rest[0], int(rest[1])
            e["start"] = int(rest[19]) if len(rest) > 19 else None
        except (OSError, ValueError, IndexError):
            e["ppid"] = None
        table[int(name)] = e
    return table


def top_rss(proc_root: str = "/proc", table: dict | None = None) -> dict | None:
    """Process holding the most memory. {name, pid, start, rss_kb, anon_kb} or None.

    Ranks on held memory (anonymous plus shmem), not resident set: ranking on resident let an
    mmap-heavy process (torrent seeder, media server, mmap'd model runner)
    win the slot with reclaimable page cache and hide the real consumer.
    Races (pid exiting mid-scan) are skipped, not fatal.
    """
    table = proc_table(proc_root) if table is None else table
    best = None
    for pid, e in table.items():
        if best is None or e["anon_kb"] > best[1]["anon_kb"]:
            best = (pid, e)
    if best is None:
        return None
    pid, e = best
    name = e.get("comm")
    if name is None:
        try:
            name = (Path(proc_root) / str(pid) / "comm").read_bytes().decode("utf-8", "replace").strip()
        except OSError:
            name = f"pid{pid}"
    return {"name": name, "pid": pid, "start": e.get("start"), "rss_kb": e["rss_kb"], "anon_kb": e["anon_kb"]}


def _statvfs(path) -> list:
    st = os.statvfs(path)
    return [st.f_blocks, st.f_bfree, st.f_bavail, st.f_frsize]


def disk_usage(paths: list, timeout_s: float | None = None, net=(), stuck=None) -> dict:
    """statvfs each path under a shared deadline. {mounts: [{mount, pct, free_kb}], numb: [path]}.

    A network mount whose transport died (VPN drop under CIFS/NFS) blocks
    statvfs indefinitely, which would block the hook and with it the prompt.
    A probe that misses the deadline reports the mount as numb, the body's
    strongest mount signal (an unfeeling limb), instead of hanging. A path
    under a mount in net (or a symlink into one) is probed in a child process
    (soma_host.bounded_calls), or not at all while an earlier probe of it still
    hangs (stuck(path)); any other path in a watchdog thread, which costs no
    process. Identical filesystems are deduped.
    """
    if timeout_s is None:
        timeout_s = _env_float("SOMA_MOUNT_TIMEOUT_MS", 150.0) / 1000.0
    results = {}

    risky = [p for p in paths if crosses(p, net)]
    held = [p for p in risky if stuck is not None and stuck(p)]
    apart = [p for p in risky if p not in held]
    if apart:
        answers, late = bounded_calls(apart, _statvfs, timeout_s)
        results.update(answers)
        held += late

    def probe(path):
        try:
            results[path] = _statvfs(path)
        except OSError:
            results[path] = None

    threads = {}
    for p in [p for p in paths if p not in risky]:
        t = threading.Thread(target=probe, args=(p,), daemon=True)
        t.start()
        threads[p] = t
    deadline = time.monotonic() + timeout_s
    mounts, numb, seen = [], [], set()
    for p in paths:
        if p in threads:
            threads[p].join(max(0.0, deadline - time.monotonic()))
        if p in held or (p in threads and threads[p].is_alive()):
            numb.append(p)
            continue
        st = results.get(p)
        if st is None:
            continue
        blocks, bfree, bavail, frsize = st
        sig = (blocks, bavail)
        if blocks == 0 or sig in seen:
            continue
        seen.add(sig)
        used = blocks - bfree
        pct = used / (used + bavail) * 100 if (used + bavail) else 0.0
        mounts.append({"mount": p, "pct": pct, "free_kb": bavail * frsize // 1024})
    return {"mounts": mounts, "numb": numb}


def self_tree_rss(proc_root: str = "/proc", self_pid: int | None = None, table: dict | None = None) -> dict | None:
    """Memory of the agent's own process tree. {name, rss_kb, anon_kb, procs} or None.

    The body boundary: 'I am heavy' is a different fact from 'the world is
    heavy'. Self is the nearest ancestor of this hook whose comm matches
    SOMA_SELF_COMM (default claude,node: the harness that spawned the hook),
    plus every descendant of that ancestor, which covers the MCP servers it
    spawned (the agent's organs) and any tool subprocesses currently running
    (the agent's own effort). Falls back to the hook's immediate parent when
    no ancestor matches; None when the chain cannot be read at all.
    """
    self_names = set(_env_list("SOMA_SELF_COMM", ["claude", "node"]))
    self_pid = self_pid if self_pid is not None else os.getpid()
    table = proc_table(proc_root) if table is None else table
    ppid_of, comm_of, rss_of, anon_of, kids_of = {}, {}, {}, {}, {}
    for pid, e in table.items():
        if e.get("ppid") is None:
            continue
        ppid = e["ppid"]
        ppid_of[pid] = ppid
        comm_of[pid] = e["comm"]
        rss_of[pid] = e["rss_kb"]
        anon_of[pid] = e["anon_kb"]
        kids_of.setdefault(ppid, []).append(pid)
    if self_pid not in ppid_of:
        return None
    anchor, walked = None, set()
    pid = self_pid
    while pid in ppid_of and pid not in walked and pid > 1:
        walked.add(pid)
        if comm_of.get(pid) in self_names:
            anchor = pid
            break
        pid = ppid_of[pid]
    if anchor is None:
        anchor = ppid_of.get(self_pid, self_pid)
        if anchor not in ppid_of:
            anchor = self_pid
    total, anon, count, queue, visited = 0, 0, 0, [anchor], set()
    while queue:
        pid = queue.pop()
        if pid in visited:
            continue
        visited.add(pid)
        total += rss_of.get(pid, 0)
        anon += anon_of.get(pid, 0)
        count += 1
        queue.extend(kids_of.get(pid, []))
    return {"name": comm_of.get(anchor, f"pid{anchor}"), "rss_kb": total, "anon_kb": anon, "procs": count}


def read_psi(proc_root: str = "/proc") -> dict:
    """Stall share per resource from /proc/pressure, "some" avg10. {cpu|memory|io: pct}.

    PSI is the strain sense: the percent of the last 10s in which at least
    one task stalled waiting on the resource. It separates busy-and-fine
    (high load, zero stall) from wedged (low load, high stall), which load
    average cannot. Absent on kernels without CONFIG_PSI; keys are simply
    missing then.
    """
    out = {}
    for res in ("cpu", "memory", "io"):
        try:
            text = (Path(proc_root) / "pressure" / res).read_text()
        except OSError:
            continue
        for line in text.splitlines():
            if line.startswith("some "):
                for tok in line.split():
                    if tok.startswith("avg10="):
                        try:
                            out[res] = float(tok.split("=", 1)[1])
                        except ValueError:
                            pass
                break
    return out


def read_counters(proc_root: str = "/proc", sys_root: str = "/sys") -> dict:
    """Damage counters and degraded-state levels for the pain channel.

    oom_kill / edac_ce / edac_ue are lifetime counters, meaningful only as
    deltas against the previous reading; md_degraded is a current level.
    Keys are absent when the kernel does not expose the source.
    """
    out = {}
    try:
        for line in (Path(proc_root) / "vmstat").read_text().splitlines():
            if line.startswith("oom_kill "):
                out["oom_kill"] = int(line.split()[1])
                break
    except (OSError, ValueError, IndexError):
        pass
    for kind in ("ce", "ue"):
        total = None
        for f in Path(sys_root, "devices/system/edac/mc").glob(f"mc*/{kind}_count"):
            try:
                total = (total or 0) + int(f.read_text().strip())
            except (OSError, ValueError):
                continue
        if total is not None:
            out[f"edac_{kind}"] = total
    degraded = None
    for f in Path(sys_root, "block").glob("md*/md/degraded"):
        try:
            degraded = (degraded or 0) + int(f.read_text().strip())
        except (OSError, ValueError):
            continue
    if degraded is not None:
        out["md_degraded"] = degraded
    return out


def read_jiffies(proc_root: str = "/proc") -> dict | None:
    """Aggregate cpu jiffies from /proc/stat. {steal, total} or None.

    Steal only means something as a delta share; the trend anchor provides
    the window. On dedicated hardware steal stays at 0 and the sense never
    surfaces; on a virtualized guest it is the only way to feel the
    hypervisor taking cycles while load average looks innocent.
    """
    try:
        line = (Path(proc_root) / "stat").read_text().splitlines()[0]
        fields = [int(x) for x in line.split()[1:]]
    except (OSError, ValueError, IndexError):
        return None
    if len(fields) < 8:
        return None
    return {"steal": fields[7], "total": sum(fields)}


def diff_events(counters: dict, prev: dict) -> dict:
    """Pain since the previous reading: positive counter deltas plus live degraded state.

    Negative deltas (counter reset after reboot) are dropped. An empty prev
    (first run) yields no deltas; the baseline simply starts.
    """
    ev = {}
    for key in ("oom_kill", "edac_ce", "edac_ue"):
        if key in counters and key in prev:
            d = counters[key] - prev[key]
            if d > 0:
                ev[key] = d
    if counters.get("md_degraded", 0) > 0:
        ev["md_degraded"] = counters["md_degraded"]
    return ev


def snapshot_anchor(state: dict, now: float) -> dict:
    """Reference point for rates: timestamp plus the level readings that trend."""
    mem = state.get("mem", {})
    top = state.get("top")
    return {
        "ts": now,
        "mem_avail_kb": mem.get("MemAvailable"),
        "disks": {d["mount"]: d["free_kb"] for d in state.get("disks", [])},
        "top": {"name": top["name"], "pid": top.get("pid"), "start": top.get("start"), "rss_kb": top["rss_kb"],
                "anon_kb": _anon_kb(top)} if top else None,
        "jiffies": state.get("jiffies"),
    }


def roll_state(prev: dict, state: dict, now: float, anchor_s: int | None = None) -> dict:
    """Next persisted state doc. Counters refresh every reading; the trend
    anchor only when it has aged past anchor_s, so rates are measured over a
    stable window even when readings come seconds apart."""
    anchor_s = anchor_s if anchor_s is not None else _env_int("SOMA_TREND_ANCHOR_S", 1800)
    anchor = prev.get("anchor")
    if (not isinstance(anchor, dict) or (now - anchor.get("ts", 0)) >= anchor_s
            or anchor.get("ts", 0) > now):
        anchor = snapshot_anchor(state, now)
    return {"counters": state.get("counters", {}), "anchor": anchor}


def compute_trends(state: dict, anchor: dict | None, now: float) -> dict:
    """Movement sense: rates of change against the anchor, in GB/h.

    mem_gb_h negative = draining (mem_tte_h = hours to empty at that rate);
    per-mount gb_h positive = filling (ttf_h = hours to full); top_gb_h only
    when the same process (pid and start time, not name) is still the top
    consumer. {} when the anchor is
    missing or younger than SOMA_TREND_MIN_DT_S (a short real burst divided
    by a tiny window extrapolates to an absurd hourly rate).
    """
    if not isinstance(anchor, dict):
        return {}
    anchor_s = _env_int("SOMA_TREND_ANCHOR_S", 1800)
    # floor must stay below the anchor refresh period or dt never reaches it
    # and trends go permanently silent
    min_dt_s = min(_env_int("SOMA_TREND_MIN_DT_S", 900), int(anchor_s * 0.75))
    dt_h = (now - anchor.get("ts", now)) / 3600.0
    if dt_h < min_dt_s / 3600.0:
        return {}
    out = {}
    avail = state.get("mem", {}).get("MemAvailable")
    a_avail = anchor.get("mem_avail_kb")
    if avail is not None and a_avail is not None:
        rate = (avail - a_avail) / 1048576 / dt_h
        out["mem_gb_h"] = rate
        if rate < 0:
            out["mem_tte_h"] = (avail / 1048576) / -rate
    disks = {}
    for d in state.get("disks", []):
        a_free = (anchor.get("disks") or {}).get(d["mount"])
        if a_free is None:
            continue
        fill = (a_free - d["free_kb"]) / 1048576 / dt_h
        entry = {"gb_h": fill}
        if fill > 0:
            entry["ttf_h"] = (d["free_kb"] / 1048576) / fill
        disks[d["mount"]] = entry
    if disks:
        out["disks"] = disks
    top, a_top = state.get("top"), anchor.get("top")
    if (top and isinstance(a_top, dict) and a_top.get("rss_kb") is not None
            and None not in (top.get("pid"), top.get("start"))
            and (top["pid"], top["start"]) == (a_top.get("pid"), a_top.get("start"))):
        out["top_gb_h"] = (_anon_kb(top) - _anon_kb(a_top)) / 1048576 / dt_h
    jif, a_jif = state.get("jiffies"), anchor.get("jiffies")
    if jif and isinstance(a_jif, dict) and a_jif.get("total") is not None:
        d_total = jif["total"] - a_jif["total"]
        d_steal = jif["steal"] - a_jif.get("steal", 0)
        if d_total > 0 and d_steal >= 0:
            out["steal_pct"] = d_steal / d_total * 100
    return out


def _state_dir(state_dir: str | None = None) -> Path:
    return Path(_ctx_state_dir(state_dir))


def load_state(state_dir: str | None = None) -> dict:
    """Previously persisted reading (counter baseline, trend anchor). {} when absent or corrupt."""
    try:
        doc = json.loads((_state_dir(state_dir) / "soma-state.json").read_text())
        return doc if isinstance(doc, dict) else {}
    except Exception:
        return {}


def save_state(doc: dict, state_dir: str | None = None) -> bool:
    """Persist the reading for the next run's deltas. Atomic replace through a pid-unique
    temp file (parallel hooks must not tear one shared temp), never raises. True when written."""
    tmp = None
    try:
        d = _state_dir(state_dir)
        private_dir(str(d), state_dir)
        tmp = d / f".soma-state.json.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8", opener=private_opener) as f:
            f.write(json.dumps(doc))
        os.replace(tmp, d / "soma-state.json")
        tmp = None
        return True
    except Exception:
        return False
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass


# hwmon chip name -> sensor class. Only classes with a threshold are read;
# anything unmatched (VRMs, embedded controllers) stays out of the line.
CHIP_CLASSES = {
    "k10temp": "cpu", "coretemp": "cpu", "zenpower": "cpu", "cpu_thermal": "cpu",
    "nvme": "disk", "drivetemp": "disk",
    "amdgpu": "gpu", "radeon": "gpu", "i915": "gpu", "nouveau": "gpu",
    "jc42": "ram", "spd5118": "ram",
    "acpitz": "acpi",
}

# Family- or instance-suffixed chip names matched by prefix
# (pch_cannonlake, pch_skylake, iwlwifi_1, ...).
CHIP_PREFIXES = (
    ("pch_", "board"),
    ("iwlwifi", "wifi"),
)


def _chip_class(name: str):
    cls = CHIP_CLASSES.get(name)
    if cls:
        return cls
    for prefix, pcls in CHIP_PREFIXES:
        if name.startswith(prefix):
            return pcls
    return None


def read_temps(hwmon_root: str = "/sys/class/hwmon") -> dict:
    """Hottest reading per sensor class from sysfs hwmon.
    {cpu|disk|gpu|ram|board|wifi|acpi: degC}.

    max() within a class so multi-device classes (two NVMe drives, several
    CCDs, paired DIMMs) report their worst sensor. Unknown chips are ignored;
    missing or malformed sysfs entries are skipped, never fatal. Readings
    outside -40..150 are dropped: ACPI zones publish placeholder sensors
    near absolute zero (-263) for trip points the firmware never wired up.
    """
    out = {}
    try:
        chips = list(Path(hwmon_root).iterdir())
    except OSError:
        return out
    for chip in chips:
        try:
            cls = _chip_class((chip / "name").read_text().strip())
        except OSError:
            continue
        if not cls:
            continue
        for probe in chip.glob("temp*_input"):
            try:
                deg = int(probe.read_text().strip()) / 1000
            except (OSError, ValueError):
                continue
            if deg < -40 or deg > 150:
                continue
            if cls not in out or deg > out[cls]:
                out[cls] = deg
    return out


def service_states(names: list) -> list:
    """systemctl is-active for a small watchlist. [(name, state)]. Empty list = no probe."""
    if not names:
        return []
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", *names],
            capture_output=True, text=True, timeout=1.5,
        )
        states = proc.stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return [(n, "unknown") for n in names]
    return list(zip(names, states + ["unknown"] * (len(names) - len(states))))


def human_kb(kb: float) -> str:
    mb = kb / 1024
    if mb < 1024:
        return f"{mb:.0f}M" if mb >= 10 else f"{mb:.1f}M"
    g = mb / 1024
    return f"{g:.0f}G" if g >= 100 else f"{g:.1f}G"


def gather(proc_root: str = "/proc", mounts: list | None = None, services: list | None = None,
           hwmon_root: str = "/sys/class/hwmon", sys_root: str = "/sys") -> dict:
    """Read the body's current state. Never raises; missing pieces are absent keys."""
    mounts = mounts if mounts is not None else _env_list("SOMA_MOUNTS", ["/", "/root/work"])
    services = services if services is not None else _env_list("SOMA_SERVICES", [])
    state = {"cores": os.cpu_count() or 1}
    try:
        state["mem"] = parse_meminfo((Path(proc_root) / "meminfo").read_text())
    except OSError:
        state["mem"] = {}
    try:
        load = parse_loadavg((Path(proc_root) / "loadavg").read_text())
    except OSError:
        load = None
    if load is not None:
        state["load"] = load
    procs = proc_table(proc_root)
    state["_procs"] = procs  # shared with the workspace senses; never persisted (roll_state)
    state["top"] = top_rss(proc_root, table=procs)
    du = disk_usage(mounts, net=risky_mounts(proc_root) if mounts else (),
                    stuck=lambda p: probe_stuck(procs, p, proc_root))
    state["disks"] = du["mounts"]
    state["numb"] = du["numb"]
    state["self"] = self_tree_rss(proc_root, table=procs)
    state["services"] = service_states(services)
    state["temps"] = read_temps(hwmon_root)
    state["psi"] = read_psi(proc_root)
    state["counters"] = read_counters(proc_root, sys_root)
    state["jiffies"] = read_jiffies(proc_root)
    return state


def _env_list(name: str, default: list) -> list:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return [s.strip() for s in raw.split(",") if s.strip()]


def assess(state: dict, th: dict | None = None, events: dict | None = None,
           trends: dict | None = None) -> dict:
    """Flag which conditions cross a threshold. {flags: set, mem_avail_pct, swap_mb, load_ratio,
    top_pct, hot, strained, events, trends}. A missing reading is None and raises nothing."""
    th = th or thresholds()
    flags = set()
    mem = state.get("mem", {})
    total = mem.get("MemTotal", 0)
    avail = mem.get("MemAvailable")
    swap_used_kb = _swap_used_kb(mem)
    mem_avail_pct = (avail / total * 100) if (total and avail is not None) else None
    swap_mb = swap_used_kb / 1024 if swap_used_kb is not None else None
    cores = state.get("cores", 1)
    load_ratio = state["load"][0] / cores if (state.get("load") and cores) else None
    top = state.get("top")
    top_pct = (_anon_kb(top) / total * 100) if (top and total) else 0.0
    own = state.get("self")
    self_pct = (_anon_kb(own) / total * 100) if (own and total) else 0.0

    if mem_avail_pct is not None and mem_avail_pct < th["mem_avail_pct"]:
        flags.add("LOW_MEM")
    if th["self_rss_pct"] and self_pct > th["self_rss_pct"]:
        flags.add("SELF")
    if state.get("numb"):
        flags.add("NUMB")
    if state.get("stale"):
        flags.add("STALE")
    if state.get("pkg"):
        flags.add("PKG")
    if swap_mb is not None and swap_mb > th["swap_mb"]:
        flags.add("SWAP")
    if load_ratio is not None and load_ratio > th["load_ratio"]:
        flags.add("LOAD")
    if th["top_rss_pct"] and top_pct > th["top_rss_pct"]:
        flags.add("TOP")
    for mount in state.get("disks", []):
        if mount["pct"] > th["disk_pct"]:
            flags.add("DISK")
    for _, svc_state in state.get("services", []):
        if svc_state not in ("active", "unknown"):
            flags.add("SVC")
    hot = set()
    for cls, deg in state.get("temps", {}).items():
        ceiling = th.get(f"temp_{cls}", 0)
        if ceiling and deg >= ceiling:
            hot.add(cls)
    if hot:
        flags.add("HOT")
    strained = set()
    if th["psi_pct"]:
        strained = {res for res, pct in state.get("psi", {}).items() if pct >= th["psi_pct"]}
    if strained:
        flags.add("STRAIN")
    events = events or {}
    if events.get("oom_kill"):
        flags.add("OOM")
    if events.get("edac_ce") or events.get("edac_ue"):
        flags.add("ECC")
    if events.get("md_degraded"):
        flags.add("RAID")
    trends = trends or {}
    tte = trends.get("mem_tte_h")
    # DRAIN needs both an imminent time-to-empty and less than half the RAM
    # left; a big one-off allocation on a mostly-free box is loading, not leaking.
    if tte is not None and tte < th["mem_tte_h"] and mem_avail_pct is not None and mem_avail_pct < 50.0:
        flags.add("DRAIN")
    for entry in trends.get("disks", {}).values():
        ttf = entry.get("ttf_h")
        if ttf is not None and ttf < th["disk_ttf_h"]:
            flags.add("FILL")
    if th["top_growth_gbh"] and trends.get("top_gb_h", 0.0) >= th["top_growth_gbh"]:
        flags.add("GROW")
    if th["steal_pct"] and trends.get("steal_pct", 0.0) >= th["steal_pct"]:
        flags.add("STEAL")
    return {
        "flags": flags,
        "mem_avail_pct": mem_avail_pct,
        "swap_mb": swap_mb,
        "load_ratio": load_ratio,
        "top_pct": top_pct,
        "self_pct": self_pct,
        "hot": hot,
        "strained": strained,
        "events": events,
        "trends": trends,
    }


def _swap_used_kb(mem: dict) -> int | None:
    if "SwapTotal" not in mem or "SwapFree" not in mem:
        return None
    return mem["SwapTotal"] - mem["SwapFree"]


def _path(p) -> str:
    return clean_text(p, PATH_SHOWN)


def _mem_figure(entry: dict, pct: float) -> str:
    """'2.7G(8.8%)' on held memory; adds ', 15.5G mapped' when file-backed pages dominate."""
    anon = _anon_kb(entry)
    mapped = entry.get("rss_kb", 0) - anon
    note = f", {human_kb(entry['rss_kb'])} mapped" if (mapped > anon and mapped >= MAPPED_NOTE_MIN_KB) else ""
    return f"{human_kb(anon)}({pct:.1f}%{note})"


def render(state: dict, a: dict) -> str:
    """One compact [system-state] line. Crossing fields carry an inline flag. A reading that is
    missing is left out; names and paths go through clean_text."""
    mem = state.get("mem", {})
    total = mem.get("MemTotal", 0)
    avail = mem.get("MemAvailable")
    swap_used = _swap_used_kb(mem)
    parts = []
    trends = a.get("trends", {})
    if total and avail is not None:
        # The shown share is assess()'s own figure, floored: it is never above the value
        # the LOW_MEM comparison saw, so `15%(LOW)` cannot appear at a threshold of 15.
        pct = a.get("mem_avail_pct")
        if pct is None:
            pct = avail / total * 100
        tag = "(LOW)" if "LOW_MEM" in a["flags"] else ""
        if "DRAIN" in a["flags"]:
            tag += f" ({trends['mem_gb_h']:+.1f}G/h, empty ~{trends['mem_tte_h']:.1f}h)(DRAIN)"
        parts.append(f"mem {human_kb(avail)}/{human_kb(total)} avail {int(pct)}%{tag}")
    if swap_used is not None:
        parts.append(f"swap {human_kb(swap_used)}" if swap_used > 0 else "swap 0")
    top = state.get("top")
    if top and total:
        tag = "(TOP)" if "TOP" in a["flags"] else ""
        if "GROW" in a["flags"]:
            tag += f" (+{trends['top_gb_h']:.1f}G/h)(GROW)"
        parts.append(f"top {clean_text(top['name'], COMM_SHOWN)} {_mem_figure(top, a['top_pct'])}{tag}")
    own = state.get("self")
    if own and total:
        tag = "(SELF)" if "SELF" in a["flags"] else ""
        parts.append(f"self {clean_text(own['name'], COMM_SHOWN)}[{own['procs']}] {_mem_figure(own, a['self_pct'])}{tag}")
    worst = max(state.get("disks", []), key=lambda d: d["pct"], default=None)
    if worst:
        tag = "(HIGH)" if "DISK" in a["flags"] else ""
        parts.append(f"{_path(worst['mount'])} {worst['pct']:.0f}%{tag}")
    if "FILL" in a["flags"]:
        mount, entry = min(
            ((m, e) for m, e in trends.get("disks", {}).items() if "ttf_h" in e),
            key=lambda kv: kv[1]["ttf_h"])
        parts.append(f"fill {_path(mount)} +{entry['gb_h']:.1f}G/h (full ~{entry['ttf_h']:.0f}h)(FILL)")
    if state.get("numb"):
        parts.append("numb: " + ",".join(_path(p) for p in state["numb"]))
    for mount in state.get("stale") or []:
        parts.append(f"{_path(mount)} STALE")
    if state.get("load"):
        tag = "(HIGH)" if "LOAD" in a["flags"] else ""
        parts.append(f"load {state['load'][0]:.1f}/{state.get('cores', 1)}{tag}")
    steal = trends.get("steal_pct")
    if steal is not None and (steal >= 0.5 or "STEAL" in a["flags"]):
        tag = "(STEAL)" if "STEAL" in a["flags"] else ""
        parts.append(f"steal {steal:.0f}%{tag}")
    psi = state.get("psi", {})
    if psi:
        tag = "(STRAIN:" + ",".join(sorted(a.get("strained", set()))) + ")" if "STRAIN" in a["flags"] else ""
        parts.append("psi " + "/".join(f"{psi[r]:.0f}" if r in psi else "-" for r in ("cpu", "memory", "io")) + f"%{tag}")
    temps = state.get("temps", {})
    if temps:
        hot = a.get("hot", set())
        seg = " ".join(
            f"{cls} {deg:.0f}" + ("(HOT)" if cls in hot else "")
            for cls, deg in sorted(temps.items())
        )
        parts.append(f"temp {seg}°C")
    ev = a.get("events", {})
    if ev:
        labels = []
        if "oom_kill" in ev:
            labels.append(f"oom-kill {ev['oom_kill']}")
        if "edac_ce" in ev:
            labels.append(f"ecc-ce +{ev['edac_ce']}")
        if "edac_ue" in ev:
            labels.append(f"ecc-ue +{ev['edac_ue']}")
        if "md_degraded" in ev:
            labels.append("raid-degraded")
        parts.append("pain " + " ".join(labels))
    down = [n for n, s in state.get("services", []) if s not in ("active", "unknown")]
    if down:
        parts.append("svc-down: " + ",".join(_path(n) for n in down))
    if state.get("pkg"):
        parts.append(f"apt busy ({_path(state['pkg'])})")
    if state.get("reboot"):
        parts.append("reboot pending")
    return "[system-state] " + (" · ".join(parts) or "no readings")


def line_for_mode(mode: str, proc_root: str = "/proc", mounts=None, services=None,
                  hwmon_root: str = "/sys/class/hwmon", sys_root: str = "/sys",
                  state_dir: str | None = None, now: float | None = None,
                  hook_input: dict | None = None, host_only: bool = False) -> str | None:
    """Top-level: gather, diff against the persisted baseline, assess, persist,
    return the line to print or None to stay silent.

    hook_input is the hook's stdin JSON; its session_id and transcript_path
    feed the context-window segment (soma_ctx). A full context (CTX), a quota projected
    to run out before its reset (QUOTA) or a model change (MODEL, said once) makes the
    line emit in pressure mode, but none of them enters last_flags: it is not a
    body condition and must not register as a transition in the pulse hook.

    host_only: the caller cannot be named (names_no_session), so the line carries the host's
    condition alone, without any part that belongs to a session, its process tree included."""
    if mode == "off":
        return None
    if host_only:
        hook_input = None
    now = now if now is not None else time.time()
    state, prev, host_events, trends, doc = _sample(proc_root, mounts, services, hwmon_root, sys_root,
                                                    state_dir, now)
    if host_only:
        state["self"] = None
    counters = state.get("counters", {})
    sid = _hook_sid(hook_input)
    sdoc = _read_session(PULSE_SUBDIR, sid, state_dir) if sid else None
    events = _session_events(counters, sdoc, host_events) if sid else host_events
    a = assess(state, events=events, trends=trends)
    doc["last_flags"] = sorted(a["flags"])
    ctx = context_reading(hook_input, state_dir, now) if hook_input else {}
    ctx_seg, ctx_high, quota = ctx.get("seg"), bool(ctx.get("high")), bool(ctx.get("quota"))
    subagent = isinstance(hook_input, dict) and bool(hook_input.get("agent_id"))
    # a pending compaction notice or model change forces the line like a full context does;
    # each is marked announced before it is printed, so it is said once and only if recorded
    compact_seg = _take_compact_notice(sid, state_dir, now) if sid and not subagent else None
    model_seg = _take_model_notice(sid, state_dir, now) if sid and not subagent else None
    work = (work_reading(hook_input, state.get("_procs"), proc_root, state_dir, now, net=state.get("_net"))
            if hook_input else {"segs": [], "force": False, "flags": set()})
    line = None
    if mode == "always" or a["flags"] or ctx_high or quota or compact_seg or model_seg or work["force"]:
        line = render(state, a)
        for seg in [ctx_seg, compact_seg, model_seg] + work["segs"]:
            if seg:
                line += " · " + seg
    # what this session has now been told, so the pulse neither repeats nor misses it
    _record_prompt_told(doc, sid, sdoc, a, line is not None, counters, state_dir, now)
    save_state(doc, state_dir)
    if line:
        log_emission(line, a["flags"] | ({"CTX"} if ctx_high else set()) | ({"QUOTA"} if quota else set())
                     | ({"COMPACT"} if compact_seg else set()) | ({"MODEL"} if model_seg else set())
                     | work["flags"], state_dir, sid=sid)
    return line


# Acute pain flags: their clearing is the delta baseline advancing, not a
# recovery. Everything else clearing is a condition genuinely passing.
ACUTE_FLAGS = {"OOM", "ECC"}

# Every flag assess() can raise; anything else in a stored told-state is junk.
KNOWN_FLAGS = {"DISK", "DRAIN", "ECC", "FILL", "GROW", "HOT", "LOAD", "LOW_MEM", "NUMB", "OOM",
               "PKG", "RAID", "SELF", "STALE", "STEAL", "STRAIN", "SVC", "SWAP", "TOP"}

# Flags logged with a line that are no body condition: they force it (or ride on it), and never
# enter last_flags or a told-state.
LINE_FLAGS = {"CTX", "QUOTA", "COMPACT", "MODEL", "PEER", "HEAD"}

# The kernel's cumulative damage counters behind the acute flags.
ACUTE_COUNTERS = ("oom_kill", "edac_ce", "edac_ue")

# A told-state timestamp this far ahead of the clock is accepted (clock skew between
# hooks); anything later is junk.
HELD_FUTURE_SLACK_S = 300


def should_pulse(prev_flags: set, cur_flags: set) -> bool:
    """Mid-turn emission gate without hold: a flag appeared, or a chronic condition cleared."""
    appeared = cur_flags - prev_flags
    recovered = (prev_flags - cur_flags) - ACUTE_FLAGS
    return bool(appeared or recovered)


def pulse_hold_s() -> int:
    """SOMA_PULSE_HOLD_S: seconds a chronic flag must stay absent before its recovery is
    announced (default 300; 0 = off, every clearing is a transition)."""
    return max(0, _env_int("SOMA_PULSE_HOLD_S", 300))


def pulse_transition(held: dict, cur_flags: set, now: float, hold_s: float) -> tuple:
    """Pure hysteresis gate. held maps each chronic flag the session has been told about and
    not yet told cleared to None (present at the last sample) or the time it first went absent.
    Returns (appeared, recovered, new_held).

    A chronic flag not in held is announced once on appearing. It counts as cleared only after
    it stayed absent for hold_s without a break (a reappearance resets the clock and is no new
    transition); then, and only then, its recovery is announced. An acute flag (ACUTE_FLAGS) in
    cur_flags is fresh by construction (a counter delta against the caller's baseline), so it is
    always in appeared; acute flags never enter new_held and an acute key in held is ignored.
    hold_s <= 0 reproduces should_pulse."""
    cur = set(cur_flags)
    chronic = cur - ACUTE_FLAGS
    appeared = (chronic - set(held)) | (cur & ACUTE_FLAGS)
    recovered = set()
    new_held = {f: None for f in chronic}
    for f, absent_since in held.items():
        if f in cur or f in ACUTE_FLAGS:
            continue
        since = absent_since if isinstance(absent_since, (int, float)) and absent_since <= now else now
        if now - since >= hold_s:
            recovered.add(f)
        else:
            new_held[f] = since
    return appeared, recovered, new_held


def read_payload(stream=None) -> tuple:
    """(raw text, payload dict or None) of a hook's stdin, read whole: a tool result runs to many
    megabytes, and a cut document loses the session id with everything else. Raw is None when
    stdin cannot be read. Never raises."""
    try:
        raw = (stream or sys.stdin.buffer).read().decode("utf-8", "replace")
    except Exception:
        return None, None
    try:
        payload = json.loads(raw) if raw.strip() else None
    except Exception:  # ValueError, RecursionError on absurd nesting, anything else
        payload = None
    return raw, payload if isinstance(payload, dict) else None


def attributable(payload) -> bool:
    """Whether a hook payload names a session."""
    sid = payload.get("session_id") if isinstance(payload, dict) else None
    return isinstance(sid, str) and any(c.isascii() and c.isalnum() for c in sid)


def names_no_session(raw, payload) -> bool:
    """Whether read_payload's result is a hook call that cannot be tied to a session: stdin
    unreadable, or content that does not parse or carries no session id. Empty stdin is a manual
    run, not this."""
    return raw is None or (bool(raw.strip()) and not attributable(payload))


def _hook_sid(hook_input) -> str | None:
    return _safe_id(hook_input.get("session_id")) if isinstance(hook_input, dict) else None


def _finite(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and v not in (float("inf"), float("-inf"))


def _clean_held(raw, now: float | None = None) -> dict | None:
    """A stored told-state, junk dropped: keys that are not chronic flag names, values that
    are not None or a finite number no later than now + HELD_FUTURE_SLACK_S. At most 64 entries."""
    if not isinstance(raw, dict):
        return None
    limit = (time.time() if now is None else now) + HELD_FUTURE_SLACK_S
    out = {}
    for k, v in list(raw.items())[:64]:
        if not isinstance(k, str) or k not in KNOWN_FLAGS or k in ACUTE_FLAGS:
            continue
        if v is None or (_finite(v) and v <= limit):
            out[k] = v
    return out


def _clean_counters(raw) -> dict:
    """A stored acute-counter baseline: only the known counters with a non-negative integer value."""
    if not isinstance(raw, dict):
        return {}
    return {k: raw[k] for k in ACUTE_COUNTERS
            if isinstance(raw.get(k), int) and not isinstance(raw.get(k), bool) and raw[k] >= 0}


def _acute_baseline(counters: dict) -> dict:
    return {k: counters[k] for k in ACUTE_COUNTERS if isinstance(counters.get(k), int)}


def _has_counter_baseline(sdoc) -> bool:
    return isinstance(sdoc, dict) and isinstance(sdoc.get("counters"), dict)


def _session_events(counters: dict, sdoc: dict | None, host_events: dict | None = None) -> dict:
    """Events as this session sees them. From its second contact on: the acute counters diffed
    against the session's own baseline (a counter that went backwards, or a junk baseline, yields
    nothing), plus the live degraded levels. At its first contact (no session file, or one
    without a counter baseline): host_events, the host-wide delta since the host's last sample,
    as v0.10.0 reported it (empty when the host has no counters yet); the caller then stores
    the session's own baseline."""
    if not _has_counter_baseline(sdoc):
        return dict(host_events) if isinstance(host_events, dict) else {}
    return diff_events(counters, _clean_counters(sdoc.get("counters")))


def _seed_held(prev: dict) -> dict:
    """Host-wide told-state for callers without a session id: the stored record, else the
    last sampled chronic flags as a baseline. Acute flags never seed."""
    held = _clean_held(prev.get("pulse_held"))
    if held is not None:
        return held
    flags = prev.get("last_flags")
    return {f: None for f in flags if isinstance(f, str) and f not in ACUTE_FLAGS} if isinstance(flags, list) else {}


def _carry_pulse_held(prev: dict, doc: dict) -> None:
    if isinstance(prev.get("pulse_held"), dict):
        doc["pulse_held"] = prev["pulse_held"]


def _sample(proc_root, mounts, services, hwmon_root, sys_root, state_dir, now):
    _prune_compact(state_dir)
    state = gather(proc_root, mounts, services, hwmon_root, sys_root)
    prev = load_state(state_dir)
    host_events = diff_events(state.get("counters", {}), prev.get("counters", {}))
    trends = compute_trends(state, prev.get("anchor"), now)
    doc = roll_state(prev, state, now)
    _carry_pulse_held(prev, doc)
    # host preconditions: the stale-mount back-off lives in the host-wide state
    def stamp(stamps):  # the probe attempt is on disk BEFORE the probe, for parallel sessions
        fresh = load_state(state_dir)
        fresh["net_probe"] = dict(stamps)
        save_state(fresh, state_dir)

    def reread():  # stamps another hook wrote since this one read the state
        return load_state(state_dir).get("net_probe")

    host = host_reading(proc_root, state.get("_procs"), prev.get("stale"), now,
                        prev.get("net_probe"), stamp, reread)
    state["stale"], state["pkg"], state["reboot"] = host["stale"], host["pkg"], host["reboot"]
    state["_net"] = list(host.get("net") or []) + list(host["stale"])
    if host["record"]:
        doc["stale"] = host["record"]
    if host.get("stamps"):
        doc["net_probe"] = host["stamps"]
    return state, prev, host_events, trends, doc


def pulse_line(proc_root: str = "/proc", mounts=None, services=None,
               hwmon_root: str = "/sys/class/hwmon", sys_root: str = "/sys",
               state_dir: str | None = None, now: float | None = None,
               hook_input: dict | None = None, hold_s: float | None = None) -> str | None:
    """Mid-turn proprioception for PostToolUse: emit only on transitions.

    The prompt-time hook re-orients at every prompt; at tool cadence that
    would be spam. This emits only when the body's condition changes while
    the agent is acting: something crossed a threshold, or a chronic
    condition passed (after a hold, so a value hovering on a threshold does
    not flap). A long healthy turn costs zero lines.

    Delivery is per session, in <state_dir>/soma-pulse/<session_id>.json:
    the chronic flags this session has been told (with the hold), and its own
    baseline of the kernel's cumulative OOM/ECC counters, so an acute event is
    heard by every session independently. Only the session's own main-agent
    samples (this and the prompt hook) touch that file: a tool call inside a
    subagent (hook_input carries agent_id) announces nothing and leaves it
    alone (nor advances the host counters), so the main agent hears the event on
    its next call. A first contact (no session file, or one without a counter
    baseline) is told the standing flags once and the acute events the host has
    seen since its last sample, then takes its own counter baseline. Without a session id (or with an
    older soma_ctx.py) the told-state and counters are host-wide. Nothing is
    announced unless the told-state it implies was written.
    """
    if os.environ.get("SOMA_PULSE", "transition") == "off":
        return None
    now = now if now is not None else time.time()
    hold_s = pulse_hold_s() if hold_s is None else hold_s
    state, prev, host_events, trends, doc = _sample(proc_root, mounts, services, hwmon_root, sys_root,
                                                    state_dir, now)
    counters = state.get("counters", {})
    sid = _hook_sid(hook_input)
    subagent = isinstance(hook_input, dict) and bool(hook_input.get("agent_id"))
    sdoc = _read_session(PULSE_SUBDIR, sid, state_dir) if sid and not subagent else None
    events = _session_events(counters, sdoc, host_events) if sid and not subagent else host_events
    a = assess(state, events=events, trends=trends)
    doc["last_flags"] = sorted(a["flags"])
    work = {"segs": [], "force": False, "flags": set()}
    if subagent:
        # the host counters stay where they were: a main agent's first contact (or a caller
        # without a session id) still hears what this call saw and could not announce
        if isinstance(prev.get("counters"), dict):
            doc["counters"] = prev["counters"]
        save_state(doc, state_dir)
        return None
    if sid:
        held = _clean_held(sdoc.get("held"), now) if isinstance(sdoc, dict) else None
        appeared, recovered, new_held = pulse_transition(held or {}, a["flags"], now, hold_s)
        told = _write_session(PULSE_SUBDIR, sid, {"ts": int(now), "held": new_held,
                                                  "counters": _acute_baseline(counters)}, state_dir, now)
        save_state(doc, state_dir)
        # a pending compaction notice is a reason to emit on its own (an automatic
        # compaction happens mid-turn, with no prompt after it); taken only when the
        # told-state was written, so a line that will not print never consumes it
        compact_seg = _take_compact_notice(sid, state_dir, now) if told else None
        model_seg = _take_model_notice(sid, state_dir, now) if told else None
        work = (work_reading(hook_input, state.get("_procs"), proc_root, state_dir, now, pulse=True,
                                net=state.get("_net"))
                if told else work)
    else:
        appeared, recovered, new_held = pulse_transition(_seed_held(prev), a["flags"], now, hold_s)
        doc["pulse_held"] = new_held
        told = save_state(doc, state_dir)
        compact_seg = model_seg = None
    if (appeared or recovered or compact_seg or model_seg or work["force"]) and told:
        line = render(state, a)
        for seg in [compact_seg, model_seg] + work["segs"]:
            if seg:
                line += " · " + seg
        log_emission(line, a["flags"] | ({"COMPACT"} if compact_seg else set())
                     | ({"MODEL"} if model_seg else set()) | work["flags"], state_dir, src="pulse", sid=sid)
        return line
    return None


def _age_held(held: dict | None, flags: set, now: float) -> dict:
    """A silent prompt's told-state: every held flag kept; one absent now gets its absence clock
    started at now unless it already has one, one present is reset to None. The pulse then
    announces a recovery only after the hold, and a reappearance inside it stays silent."""
    out = {}
    for f, since in (held or {}).items():
        out[f] = None if f in flags else (since if since is not None else now)
    return out


def _record_prompt_told(doc: dict, sid: str | None, sdoc, a: dict, emitted: bool,
                        counters: dict, state_dir: str | None, now: float) -> None:
    """The prompt hook's told-state. A printed line defines it: exactly the chronic flags on the
    line (a flag that cleared is thereby told-cleared). A silent prompt keeps what was told and
    starts the absence clock of each held flag that is gone (_age_held). With a session id it
    goes to the session file, with the session's acute baseline, on every prompt; without one,
    to the host-wide record (left alone by a silent prompt when there is none yet)."""
    if emitted:
        told = {f: None for f in a["flags"] if f not in ACUTE_FLAGS}
    elif sid:
        told = _age_held(_clean_held(sdoc.get("held"), now) if isinstance(sdoc, dict) else None,
                         a["flags"], now)
    else:
        held = _clean_held(doc.get("pulse_held"), now)
        if held is None:
            return
        told = _age_held(held, a["flags"], now)
    if sid:
        _write_session(PULSE_SUBDIR, sid, {"ts": int(now), "held": told,
                                           "counters": _acute_baseline(counters)}, state_dir, now)
    else:
        doc["pulse_held"] = told


def _rotate_log(path: Path) -> None:
    """At LOG_MAX_BYTES the log becomes .1, .1 becomes .2, up to LOG_KEEP. Under a lock and with the
    size looked at again inside it, so two hooks at the cap do not rotate twice."""
    try:
        if path.stat().st_size < LOG_MAX_BYTES:
            return
        import fcntl
        with open(f"{path}.lock", "w", opener=private_opener) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if path.stat().st_size < LOG_MAX_BYTES:
                return
            for n in range(LOG_KEEP - 1, 0, -1):
                if os.path.exists(f"{path}.{n}"):
                    os.replace(f"{path}.{n}", f"{path}.{n + 1}")
            os.replace(path, f"{path}.1")
    except Exception:
        return


def log_emission(line: str, flags: set, state_dir: str | None = None, src: str = "state",
                 sid: str | None = None) -> None:
    """Append an emission record (falsifiability substrate), with the session it was said to when
    that is known. Never raises."""
    if os.environ.get("SOMA_LOG", "1") != "1":
        return
    try:
        from datetime import datetime, timezone
        d = _state_dir(state_dir)
        private_dir(str(d), state_dir)
        rec = {"ts": datetime.now(timezone.utc).astimezone().isoformat(),
               "flags": sorted(flags), "line": line, "src": src}
        if sid:
            rec["sid"] = sid
        path = d / "soma-log.jsonl"
        _rotate_log(path)
        with open(path, "a", encoding="utf-8", opener=private_opener) as f:
            os.fchmod(f.fileno(), 0o600)  # a log an older version created is 0644
            f.write(json.dumps(rec) + "\n")
    except Exception:
        return
