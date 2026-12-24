"""
Host preconditions for soma (0.12.0): things that make the agent's NEXT action fail or hang.

Three readings, each cheap and each sensed before the agent acts:

  - stale network mounts: every mount in /proc/mounts whose type is in
    NET_FSTYPES or is a fuse.* one (SOMA_NET_MOUNTS = a comma list to override, 0 = off) is
    probed with statvfs, once per mount source (device field) at most every
    SOMA_NET_PROBE_S (30) s, the attempt stamped in the host-wide state before
    the probe, in a short-lived child process under a shared deadline (SOMA_NET_TIMEOUT_MS,
    300). No answer inside it = stale (a dead transport under the mount would
    hang the tool call that touches it). An error that returns (ENOENT,
    EACCES) is an answer. A child that misses the deadline is killed and
    abandoned; one the kernel will not let die is recognised by its name on later
    runs and not joined by another. While a mount is stale it is re-probed at most every
    STALE_BACKOFF_S (60 s), remembered in the host-wide state, so a dead mount
    does not add its timeout to every tool call. Body flag STALE.
    Not stat: a CIFS client answers stat of the root from its cache (0.01 ms,
    nothing on the wire), so a dead transport never showed; statvfs goes to the
    server (about 9 ms here). Between probes the last result stands.
  - package manager busy: a process whose comm is apt, apt-get, aptitude,
    dpkg, unattended-upgr (the upgrade worker, not the always-on
    unattended-upgrade-shutdown daemon whose comm is cut to the same 15
    characters; told apart by its cmdline, read only for that comm),
    autoinstaller (Plesk's updater, also what `plesk installer` runs), or packagekitd while it has a dpkg
    child, read from the hook's one /proc walk. No lock is
    probed: taking the dpkg lock even for an instant can make a real apt fail.
    SOMA_PKG=0 off. Body flag PKG.
  - reboot pending: /run/reboot-required exists (Debian/Ubuntu). A segment
    only, never a flag; it rides on a line that is emitted anyway. SOMA_REBOOT=0 off.

Pure stdlib, never raises.
"""

import binascii
import json
import math
import os
import select
import signal
import time

# with every fuse.* type (is_net_fstype)
NET_FSTYPES = {"cifs", "smb3", "smbfs", "nfs", "nfs4", "9p", "ceph", "glusterfs", "lustre", "afs", "davfs",
               "beegfs", "fuse", "fuseblk"}
CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
STUCK_AGE_S = 5.0  # a probe process this old was killed long ago and is still there
REAP_S = 0.02
PKG_COMMS = {"apt", "apt-get", "aptitude", "dpkg", "unattended-upgr", "autoinstaller"}
STALE_BACKOFF_S = 60.0
REBOOT_FILE = "/run/reboot-required"
# statvfs, not stat: a CIFS client answers stat of the mount root from its cache (measured 0.01 ms,
# no request on the wire even 6 s apart), so a dead transport never shows; statvfs goes to the server
DEFAULT_PROBE = os.statvfs
PROBE = DEFAULT_PROBE  # module-level so tests can swap in a probe that never returns
OFF = ("0", "off", "false", "no")


def _off(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in OFF


def _unescape(field: str) -> str:
    """/proc/mounts octal escapes (\\040 space, \\011 tab, \\012 newline, \\134 backslash)."""
    if "\\" not in field:
        return field
    out, i = [], 0
    while i < len(field):
        c = field[i]
        if c == "\\" and i + 3 < len(field) and field[i + 1:i + 4].isdigit():
            out.append(chr(int(field[i + 1:i + 4], 8)))
            i += 4
        else:
            out.append(c)
            i += 1
    return "".join(out)


def is_net_fstype(fstype: str) -> bool:
    """A filesystem with a server or a daemon behind it that can stop answering."""
    return fstype in NET_FSTYPES or fstype.startswith("fuse.")


def net_mount_table(proc_root: str = "/proc") -> list:
    """[(source, mount point)] of the network mounts in /proc/mounts, in order, deduped by mount
    point. Ignores SOMA_NET_MOUNTS: the workspace senses use it to stay off these paths. A root
    filesystem of such a type (a container on fuse-overlayfs) is not listed: this process runs
    from it, and every path would be under it."""
    try:
        with open(os.path.join(proc_root, "mounts"), "rb") as f:
            text = os.fsdecode(f.read())
    except OSError:
        return []
    out, seen = [], set()
    for ln in text.split("\n"):
        parts = ln.split(" ")
        if len(parts) >= 3 and is_net_fstype(parts[2]):
            mp = _unescape(parts[1])
            if mp != "/" and mp not in seen:
                seen.add(mp)
                out.append((_unescape(parts[0]), mp))
    return out


def net_mounts(proc_root: str = "/proc") -> list:
    """Network mount points, in /proc/mounts order, deduped. [] when off or unreadable."""
    raw = os.environ.get("SOMA_NET_MOUNTS")
    if raw is None:
        return [mp for _, mp in net_mount_table(proc_root)]
    if raw.strip().lower() in OFF:
        return []
    return [s.strip() for s in raw.split(",") if s.strip()]


def risky_mounts(proc_root: str = "/proc") -> list:
    """Every mount point a probe can hang on: the discovered ones plus SOMA_NET_MOUNTS."""
    return list(dict.fromkeys([mp for _, mp in net_mount_table(proc_root)] + net_mounts(proc_root)))


def probe_name(path: str) -> str:
    """The process name of the child probing path (fits the kernel's 15 characters)."""
    return f"soma-{binascii.crc32(os.fsencode(path)):08x}"


def probe_stuck(table, path: str, proc_root: str = "/proc") -> bool:
    """Whether an earlier probe of path is still there, killed but held by the kernel. That is the
    answer already; another probe would only add one more unkillable process per run."""
    if not isinstance(table, dict):
        return False
    name = probe_name(path)
    starts = [e.get("start") for e in table.values()
              if e.get("comm") == name and e.get("state") not in ("Z", "X")]
    starts = [s for s in starts if isinstance(s, int)]
    if not starts:
        return False
    try:
        with open(os.path.join(proc_root, "uptime")) as f:
            up = float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return False
    return up - min(starts) / CLK_TCK >= STUCK_AGE_S


def _probe_child(fn, path: str, wfd: int) -> None:
    """The child's whole life: detach from the hook, call fn, write the answer, exit. It must not
    keep the hook's stdout open, since the harness waits for that pipe to close."""
    try:
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        for fd in [int(n) for n in os.listdir("/proc/self/fd")]:
            if fd > 2 and fd != wfd:
                try:
                    os.close(fd)
                except OSError:  # the listing's own descriptor
                    pass
        with open("/proc/self/comm", "w") as f:
            f.write(probe_name(path))
    except Exception:
        pass
    try:
        value = fn(path)
        data = json.dumps(value if isinstance(value, (list, dict)) else None)
    except Exception:  # an error that returns is an answer
        data = "null"
    os.write(wfd, data.encode())


def _reap(pids: list, timeout_s: float) -> None:
    """Collect ended children without ever blocking on one the kernel will not let go."""
    end = time.monotonic() + timeout_s
    while pids:
        for pid in list(pids):
            try:
                if os.waitpid(pid, os.WNOHANG)[0] == 0:
                    continue
            except OSError:
                pass
            pids.remove(pid)
        if not pids or time.monotonic() >= end:
            return
        time.sleep(0.0005)


def bounded_calls(paths: list, fn, timeout_s: float) -> tuple:
    """fn(path) for each path, each in its own short-lived child process, under one shared
    deadline. Returns (results {path: the list or dict fn returned, else None}, hung [paths
    unanswered at the deadline]).

    Processes, not threads: a thread stuck in an uninterruptible filesystem call keeps the whole
    hook process, and the stdout pipe the harness reads, alive after exit and after SIGKILL. A
    child that misses the deadline is killed and left behind."""
    results, hung, fds, pids = {}, [], {}, []
    deadline = time.monotonic() + timeout_s
    for p in dict.fromkeys(paths):
        rfd, wfd = os.pipe()
        try:
            pid = os.fork()
        except OSError:  # no process to spare: nothing is known about this path
            os.close(rfd)
            os.close(wfd)
            results[p] = None
            continue
        if pid == 0:
            try:
                _probe_child(fn, p, wfd)
            finally:
                os._exit(0)
        os.close(wfd)
        fds[rfd] = (p, pid)
        pids.append(pid)
    poll = select.poll()
    for rfd in fds:
        poll.register(rfd, select.POLLIN | select.POLLHUP)
    while fds:
        ready = poll.poll(max(0, math.ceil((deadline - time.monotonic()) * 1000)))
        if not ready:
            break
        for rfd, _ in ready:
            p, _ = fds.pop(rfd)
            poll.unregister(rfd)
            try:
                results[p] = json.loads(os.read(rfd, 4096) or b"null")
            except (OSError, ValueError):
                results[p] = None
            os.close(rfd)
    for rfd, (p, pid) in fds.items():
        hung.append(p)
        os.close(rfd)
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    _reap(pids, REAP_S)
    return results, [p for p in paths if p in hung]


def _timeout_s() -> float:
    try:
        return max(0.01, float(os.environ.get("SOMA_NET_TIMEOUT_MS", "300")) / 1000.0)
    except ValueError:
        return 0.3


def _valid_ts(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf")


def probe_interval_s() -> float:
    try:
        return max(0.0, float(os.environ.get("SOMA_NET_PROBE_S", "30")))
    except ValueError:
        return 30.0


def stale_mounts(mounts: list, record, now: float, probe=None, timeout_s: float | None = None,
                 stamps: dict | None = None, interval_s: float = 0.0, stamp=None, reread=None,
                 stuck=None) -> tuple:
    """(stale [mount points], new record {source: time of the last probe that hung}).

    mounts: mount points, or (source, mount point) pairs; one probe per source (its first mount
    point), the answer applied to all its mount points. A source in the record probed less than
    STALE_BACKOFF_S ago is not probed again and stays stale. With stamps (a dict {source: time of
    the last probe attempt}, updated in place), a source attempted less than interval_s ago is not
    probed and its last result stands. When a probe looks due, reread() (the stamps on disk now,
    one small read) is consulted first, since stamps were read at hook start: a source another
    hook stamped meanwhile is not probed. Due sources are stamped, and stamp(stamps) is called,
    BEFORE the probe; a hook starting while another probes may still probe once. A due source
    whose earlier probe still hangs (stuck(mount point)) is stale without a new one. A record time in the
    future (clock went backwards) or junk means probe now. Sources no longer listed drop out."""
    probe = PROBE if probe is None else probe
    timeout_s = _timeout_s() if timeout_s is None else timeout_s
    record = record if isinstance(record, dict) else {}
    pairs = [m if isinstance(m, tuple) else (m, m) for m in mounts]
    first = {}
    for src, mp in pairs:
        first.setdefault(src, mp)
    new, to_probe = {}, []
    for src in first:
        t = record.get(src)
        a = stamps.get(src) if isinstance(stamps, dict) else None
        if _valid_ts(t) and 0 <= now - t < STALE_BACKOFF_S:
            new[src] = t
        elif _valid_ts(a) and 0 <= now - a < interval_s:
            if _valid_ts(t) and 0 <= now - t:
                new[src] = t  # a probe is due elsewhere; the last result stands
        else:
            to_probe.append(src)
    if to_probe and reread is not None and isinstance(stamps, dict):
        try:
            disk = reread()
        except Exception:
            disk = None
        disk = disk if isinstance(disk, dict) else {}
        for src in [x for x in to_probe if _valid_ts(disk.get(x)) and 0 <= now - disk[x] < interval_s]:
            to_probe.remove(src)
            stamps[src] = disk[src]
            t = record.get(src)
            if _valid_ts(t) and 0 <= now - t:
                new[src] = t  # another hook is probing it; the last result stands
    if isinstance(stamps, dict):
        for k in [k for k in stamps if k not in first]:
            del stamps[k]
        if to_probe:
            stamps.update({src: now for src in to_probe})
            if stamp is not None:
                try:
                    stamp(stamps)
                except Exception:
                    pass
    for src in [x for x in to_probe if stuck is not None and stuck(first[x])]:
        to_probe.remove(src)
        new[src] = now
    if to_probe:
        _, hung = bounded_calls([first[s] for s in to_probe], probe, timeout_s)
        for src in to_probe:
            if first[src] in hung:
                new[src] = now
    stale = [mp for src, mp in pairs if src in new]
    return stale, new


def _upgrade_worker(proc_root: str, pid) -> bool:
    """comm unattended-upgr is the kernel's 15-character cut of both unattended-upgrade (the
    worker that runs apt) and unattended-upgrade-shutdown (an always-on daemon that holds
    nothing). Only the worker counts; an unreadable cmdline is not counted (print less)."""
    try:
        with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as f:
            argv = f.read(4096).split(b"\0")
    except OSError:
        return False
    return not any(a.rstrip(b"/").endswith(b"unattended-upgrade-shutdown") for a in argv[:3])


def pkg_busy(table, proc_root: str = "/proc") -> str | None:
    """Comma-joined sorted comms of the processes holding the package manager, None when idle or off."""
    if _off("SOMA_PKG") or not isinstance(table, dict):
        return None
    found = set()
    dpkg_parents = set()
    for pid, e in table.items():
        if e.get("state") in ("Z", "X"):
            continue
        comm = e.get("comm")
        if comm in PKG_COMMS and (comm != "unattended-upgr" or _upgrade_worker(proc_root, pid)):
            found.add(comm)
        if comm == "dpkg":
            dpkg_parents.add(e.get("ppid"))
    for pid in dpkg_parents:
        e = table.get(pid)
        if e and e.get("comm") == "packagekitd" and e.get("state") not in ("Z", "X"):
            found.add("packagekitd")
    return ",".join(sorted(found)) or None


def reboot_pending() -> bool:
    if _off("SOMA_REBOOT"):
        return False
    try:
        return os.path.exists(REBOOT_FILE)
    except Exception:
        return False


def host_reading(proc_root: str, table, record, now: float, stamps=None, stamp=None, reread=None) -> dict:
    """{stale, record, stamps, net, pkg, reboot}; never raises (a failing piece reads as healthy).
    net: every network mount point (discovered, plus any SOMA_NET_MOUNTS entries), for the
    workspace senses to stay off."""
    out = {"stale": [], "record": {}, "stamps": {}, "net": [], "pkg": None, "reboot": False}
    try:
        table_m = net_mount_table(proc_root)
        mounts = net_mounts(proc_root)
        out["net"] = risky_mounts(proc_root)
        if mounts:
            if os.environ.get("SOMA_NET_MOUNTS") is None:
                entries = table_m
            else:
                src = {mp: s for s, mp in table_m}
                entries = [(src.get(m, m), m) for m in mounts]
            st = dict(stamps) if isinstance(stamps, dict) else {}
            st = {k: v for k, v in st.items() if _valid_ts(v)}
            out["stale"], out["record"] = stale_mounts(entries, record, now, stamps=st,
                                                       interval_s=probe_interval_s(), stamp=stamp,
                                                       reread=reread,
                                                       stuck=lambda mp: probe_stuck(table, mp, proc_root))
            out["stamps"] = st
    except Exception:
        pass
    try:
        out["pkg"] = pkg_busy(table, proc_root)
    except Exception:
        pass
    out["reboot"] = reboot_pending()
    return out
