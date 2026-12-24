import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "hooks"))
import soma_lib  # noqa: E402


def test_parse_meminfo():
    text = (
        "MemTotal:       64000000 kB\n"
        "MemFree:         1000000 kB\n"
        "MemAvailable:   36000000 kB\n"
        "SwapTotal:       2000000 kB\n"
        "SwapFree:        1000000 kB\n"
    )
    m = soma_lib.parse_meminfo(text)
    assert m["MemTotal"] == 64000000
    assert m["MemAvailable"] == 36000000
    assert m["SwapTotal"] == 2000000
    assert m["SwapFree"] == 1000000


def test_parse_loadavg():
    assert soma_lib.parse_loadavg("1.20 2.30 3.40 1/234 5678") == (1.2, 2.3, 3.4)
    assert soma_lib.parse_loadavg("garbage") is None


def test_human_kb():
    assert soma_lib.human_kb(512) == "0.5M"
    assert soma_lib.human_kb(50000) == "49M"
    assert soma_lib.human_kb(6500000) == "6.2G"
    assert soma_lib.human_kb(16252928) == "15.5G"
    assert soma_lib.human_kb(110 * 1024 * 1024) == "110G"  # decimals dropped above 100G


def test_top_rss(tmp_path):
    for pid, pages, name in [("100", 50, "small"), ("200", 500, "big"), ("300", 10, "tiny")]:
        d = tmp_path / pid
        d.mkdir()
        (d / "statm").write_text(f"1000 {pages} 100 1 0 200 0\n")
        (d / "comm").write_text(name + "\n")
    (tmp_path / "notapid").mkdir()  # non-numeric, ignored
    top = soma_lib.top_rss(str(tmp_path))
    assert top["name"] == "big"
    assert top["rss_kb"] == int(500 * soma_lib.PAGE_KB)
    assert top["anon_kb"] == int((500 - 100) * soma_lib.PAGE_KB)


def test_top_rss_empty(tmp_path):
    assert soma_lib.top_rss(str(tmp_path)) is None


def test_assess_low_mem():
    state = {
        "cores": 16,
        "mem": {"MemTotal": 1000, "MemAvailable": 50, "SwapTotal": 0, "SwapFree": 0},
        "load": (0.5, 0, 0), "top": None, "disks": [], "services": [],
    }
    a = soma_lib.assess(state)
    assert "LOW_MEM" in a["flags"]


def test_assess_healthy_is_silent():
    state = {
        "cores": 16,
        "mem": {"MemTotal": 64000000, "MemAvailable": 36000000, "SwapTotal": 2000000, "SwapFree": 2000000},
        "load": (1.2, 0, 0),
        "top": {"name": "x", "rss_kb": 1000000},
        "disks": [{"mount": "/", "pct": 50.0, "free_kb": 1}],
        "services": [],
    }
    assert soma_lib.assess(state)["flags"] == set()


def test_assess_top_dominant():
    # 16252928 kB / 64000000 kB = 25.4% > 25% default
    state = {
        "cores": 16,
        "mem": {"MemTotal": 64000000, "MemAvailable": 36000000, "SwapTotal": 0, "SwapFree": 0},
        "load": (1.0,), "top": {"name": "mnemos-mcp", "rss_kb": 16252928},
        "disks": [], "services": [],
    }
    assert "TOP" in soma_lib.assess(state)["flags"]


def test_assess_swap_load_disk_svc():
    state = {
        "cores": 4,
        "mem": {"MemTotal": 1000000, "MemAvailable": 500000, "SwapTotal": 1000000, "SwapFree": 0},
        "load": (8.0, 0, 0), "top": None,
        "disks": [{"mount": "/", "pct": 90.0, "free_kb": 1}],
        "services": [("mariadb", "failed")],
    }
    flags = soma_lib.assess(state)["flags"]
    assert {"SWAP", "LOAD", "DISK", "SVC"} <= flags


def test_assess_unknown_service_not_flagged():
    state = {
        "cores": 16, "mem": {"MemTotal": 100, "MemAvailable": 90},
        "load": (0.1,), "top": None, "disks": [], "services": [("x", "unknown")],
    }
    assert "SVC" not in soma_lib.assess(state)["flags"]


def test_render_carries_flags():
    state = {
        "cores": 16,
        "mem": {"MemTotal": 64000000, "MemAvailable": 3000000, "SwapTotal": 1000000, "SwapFree": 0},
        "load": (20.0, 0, 0),
        "top": {"name": "mnemos-mcp", "rss_kb": 16252928},
        "disks": [{"mount": "/", "pct": 90.0, "free_kb": 1}],
        "services": [],
    }
    a = soma_lib.assess(state)
    line = soma_lib.render(state, a)
    assert line.startswith("[system-state]")
    assert "(LOW)" in line and "(TOP)" in line and "(HIGH)" in line
    assert "mnemos-mcp" in line
    assert "avail 4%(LOW)" in line  # 3000000/64000000 = 4.69%, floored


def _mem_state(avail, total=64000000):
    return {"cores": 16, "mem": {"MemTotal": total, "MemAvailable": avail, "SwapTotal": 0, "SwapFree": 0},
            "load": (0.1, 0, 0), "top": None, "disks": [], "services": []}


def test_render_mem_shows_available_share_on_healthy_line():
    state = _mem_state(9856000, total=64910000)  # 15.18%
    line = soma_lib.render(state, soma_lib.assess(state))
    assert "mem 9.4G/61.9G avail 15% " in line + " "
    assert "(LOW)" not in line


def test_render_mem_percentage_and_flag_from_one_value(monkeypatch):
    monkeypatch.setenv("SOMA_MEM_AVAIL_PCT", "15")
    exact = _mem_state(9600000, total=64000000)  # exactly 15.0: not below 15
    line = soma_lib.render(exact, soma_lib.assess(exact))
    assert "avail 15%" in line and "(LOW)" not in line
    under = _mem_state(9599000, total=64000000)  # 14.998: flagged, floored to 14
    line = soma_lib.render(under, soma_lib.assess(under))
    assert "avail 14%(LOW)" in line and "15%(LOW)" not in line


def _fake_proc(tmp_path, avail=36000000, total=64000000, swap_total=0, swap_free=0, load="1.0"):
    (tmp_path / "meminfo").write_text(
        f"MemTotal: {total} kB\nMemAvailable: {avail} kB\n"
        f"SwapTotal: {swap_total} kB\nSwapFree: {swap_free} kB\n"
    )
    (tmp_path / "loadavg").write_text(f"{load} 1.0 1.0 1/1 1\n")
    d = tmp_path / "1"
    d.mkdir()
    (d / "statm").write_text("100 10 1 1 0 1 0\n")
    (d / "comm").write_text("init\n")
    return tmp_path


def test_line_for_mode_off():
    assert soma_lib.line_for_mode("off") is None


def _lfm(mode, proc, **kw):
    return soma_lib.line_for_mode(
        mode, proc_root=str(proc), mounts=[], services=[],
        hwmon_root=str(proc / "no-hwmon"), sys_root=str(proc / "no-sys"),
        state_dir=str(proc / "state"), **kw)


def test_line_for_mode_pressure_silent_on_healthy(tmp_path):
    assert _lfm("pressure", _fake_proc(tmp_path)) is None


def test_line_for_mode_always_emits_on_healthy(tmp_path):
    line = _lfm("always", _fake_proc(tmp_path))
    assert line and line.startswith("[system-state]")


def test_line_for_mode_pressure_emits_on_swap(tmp_path):
    proc = _fake_proc(tmp_path, swap_total=2000000, swap_free=0)  # ~1.9G swap used > 256M
    line = _lfm("pressure", proc)
    assert line and "swap" in line


def _fake_hwmon(tmp_path, chips):
    root = tmp_path / "hwmon"
    root.mkdir(exist_ok=True)
    for i, (name, temps) in enumerate(chips):
        d = root / f"hwmon{i}"
        d.mkdir()
        (d / "name").write_text(name + "\n")
        for j, milli in enumerate(temps, start=1):
            (d / f"temp{j}_input").write_text(f"{milli}\n")
    return str(root)


def test_read_temps_classifies_and_takes_max(tmp_path):
    root = _fake_hwmon(tmp_path, [
        ("nvme", [27000, 26000]),
        ("nvme", [30000]),
        ("k10temp", [42000]),
        ("amdgpu", [39000]),
        ("ucsi_source_psy_1", [55000]),  # unknown chip class, ignored
    ])
    assert soma_lib.read_temps(root) == {"disk": 30.0, "cpu": 42.0, "gpu": 39.0}


def test_read_temps_extended_classes_prefixes_and_bogus_filter(tmp_path):
    root = _fake_hwmon(tmp_path, [
        ("jc42", [47000]),
        ("jc42", [49000]),               # second DIMM, hotter, wins the class
        ("pch_cannonlake", [52000]),     # prefix match -> board
        ("iwlwifi_1", [44000]),          # instance-suffixed prefix match -> wifi
        ("acpitz", [-263200, 27000]),    # placeholder near absolute zero dropped
    ])
    assert soma_lib.read_temps(root) == {
        "ram": 49.0, "board": 52.0, "wifi": 44.0, "acpi": 27.0,
    }


def test_read_temps_missing_root(tmp_path):
    assert soma_lib.read_temps(str(tmp_path / "absent")) == {}


def test_read_temps_malformed_skipped(tmp_path):
    root = _fake_hwmon(tmp_path, [("k10temp", [])])
    (Path(root) / "hwmon0" / "temp1_input").write_text("garbage\n")
    assert soma_lib.read_temps(root) == {}


def _healthy_state(**overrides):
    state = {
        "cores": 16,
        "mem": {"MemTotal": 64000000, "MemAvailable": 36000000, "SwapTotal": 0, "SwapFree": 0},
        "load": (0.1, 0, 0), "top": None, "disks": [], "services": [], "temps": {},
    }
    state.update(overrides)
    return state


def test_assess_flags_hot():
    a = soma_lib.assess(_healthy_state(temps={"cpu": 91.0, "disk": 35.0}))
    assert "HOT" in a["flags"]
    assert a["hot"] == {"cpu"}


def test_assess_temp_class_zero_disables(monkeypatch):
    monkeypatch.setenv("SOMA_TEMP_CPU", "0")
    a = soma_lib.assess(_healthy_state(temps={"cpu": 99.0}))
    assert "HOT" not in a["flags"]


def test_render_temp_segment_and_hot_tag():
    state = _healthy_state(temps={"cpu": 91.0, "disk": 30.0, "gpu": 39.0})
    a = soma_lib.assess(state)
    line = soma_lib.render(state, a)
    assert "temp cpu 91(HOT) disk 30 gpu 39\u00b0C" in line


def test_render_no_temp_segment_when_absent():
    state = _healthy_state()
    a = soma_lib.assess(state)
    assert "temp" not in soma_lib.render(state, a)


def _fake_psi(proc, cpu="0.00", mem="0.00", io="0.00"):
    d = proc / "pressure"
    d.mkdir(exist_ok=True)
    for res, v in (("cpu", cpu), ("memory", mem), ("io", io)):
        (d / res).write_text(
            f"some avg10={v} avg60=0.00 avg300=0.00 total=1\n"
            f"full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
    return proc


def test_read_psi(tmp_path):
    _fake_psi(tmp_path, cpu="1.50", io="38.20")
    assert soma_lib.read_psi(str(tmp_path)) == {"cpu": 1.5, "memory": 0.0, "io": 38.2}


def test_read_psi_missing(tmp_path):
    assert soma_lib.read_psi(str(tmp_path)) == {}


def _fake_sys(tmp_path, ce=None, ue=None, degraded=None):
    sys_root = tmp_path / "sys"
    if ce is not None or ue is not None:
        mc = sys_root / "devices/system/edac/mc/mc0"
        mc.mkdir(parents=True)
        if ce is not None:
            (mc / "ce_count").write_text(f"{ce}\n")
        if ue is not None:
            (mc / "ue_count").write_text(f"{ue}\n")
    if degraded is not None:
        md = sys_root / "block/md0/md"
        md.mkdir(parents=True)
        (md / "degraded").write_text(f"{degraded}\n")
    return str(sys_root)


def test_read_counters(tmp_path):
    (tmp_path / "vmstat").write_text("nr_free_pages 100\noom_kill 7\n")
    sys_root = _fake_sys(tmp_path, ce=3, ue=0, degraded=1)
    c = soma_lib.read_counters(str(tmp_path), sys_root)
    assert c == {"oom_kill": 7, "edac_ce": 3, "edac_ue": 0, "md_degraded": 1}


def test_read_counters_absent_sources(tmp_path):
    assert soma_lib.read_counters(str(tmp_path), str(tmp_path / "sys")) == {}


def test_diff_events():
    cur = {"oom_kill": 9, "edac_ce": 5, "edac_ue": 0, "md_degraded": 0}
    prev = {"oom_kill": 7, "edac_ce": 5, "edac_ue": 0, "md_degraded": 0}
    assert soma_lib.diff_events(cur, prev) == {"oom_kill": 2}
    assert soma_lib.diff_events(cur, {}) == {}  # first run, baseline only
    reset = {"oom_kill": 1, "edac_ce": 0, "edac_ue": 0}
    assert soma_lib.diff_events(reset, prev) == {}  # counter reset, no negative pain
    assert soma_lib.diff_events({"md_degraded": 1}, {"md_degraded": 1}) == {"md_degraded": 1}  # chronic


def test_assess_strain_and_pain_flags():
    state = _healthy_state(psi={"cpu": 1.0, "memory": 0.0, "io": 40.0})
    a = soma_lib.assess(state, events={"oom_kill": 1, "edac_ce": 2})
    assert {"STRAIN", "OOM", "ECC"} <= a["flags"]
    assert a["strained"] == {"io"}


def test_render_psi_and_pain_segments():
    state = _healthy_state(psi={"cpu": 1.0, "memory": 0.0, "io": 40.0})
    a = soma_lib.assess(state, events={"oom_kill": 2, "md_degraded": 1})
    line = soma_lib.render(state, a)
    assert "psi 1/0/40%(STRAIN:io)" in line
    assert "pain oom-kill 2 raid-degraded" in line


def test_state_roundtrip(tmp_path):
    soma_lib.save_state({"counters": {"oom_kill": 1}}, str(tmp_path))
    assert soma_lib.load_state(str(tmp_path)) == {"counters": {"oom_kill": 1}}
    (tmp_path / "soma-state.json").write_text("not json{")
    assert soma_lib.load_state(str(tmp_path)) == {}


def test_line_for_mode_pressure_emits_on_oom_delta(tmp_path):
    proc = _fake_proc(tmp_path)
    (proc / "vmstat").write_text("oom_kill 5\n")
    assert _lfm("pressure", proc) is None  # first run: baseline, no pain
    (proc / "vmstat").write_text("oom_kill 6\n")
    line = _lfm("pressure", proc)
    assert line and "pain oom-kill 1" in line
    assert _lfm("pressure", proc) is None  # delta consumed, silent again


def _anchor(ts=0.0, avail_kb=40000000, disks=None, top=None):
    return {"ts": ts, "mem_avail_kb": avail_kb,
            "disks": disks if disks is not None else {"/": 200000000},
            "top": top}


def test_compute_trends_mem_drain_and_tte():
    state = _healthy_state(mem={"MemTotal": 64000000, "MemAvailable": 30000000,
                                "SwapTotal": 0, "SwapFree": 0})
    t = soma_lib.compute_trends(state, _anchor(ts=0.0, avail_kb=40000000), now=3600.0)
    assert round(t["mem_gb_h"], 2) == round(-10000000 / 1048576, 2)  # ~-9.5G/h
    assert round(t["mem_tte_h"], 1) == 3.0  # 30G left at ~9.5G/h


def test_compute_trends_disk_fill_and_top_growth():
    state = _healthy_state(
        disks=[{"mount": "/", "pct": 50.0, "free_kb": 190000000}],
        top={"name": "mnemos-mcp", "pid": 5, "start": 9, "rss_kb": 11000000})
    anchor = _anchor(ts=0.0, top={"name": "mnemos-mcp", "pid": 5, "start": 9, "rss_kb": 9000000})
    t = soma_lib.compute_trends(state, anchor, now=3600.0)
    assert t["disks"]["/"]["gb_h"] > 9  # ~9.5G/h fill
    assert t["disks"]["/"]["ttf_h"] < 20
    assert round(t["top_gb_h"], 1) == round(2000000 / 1048576, 1)


def test_compute_trends_guards():
    state = _healthy_state()
    assert soma_lib.compute_trends(state, None, now=100.0) == {}
    assert soma_lib.compute_trends(state, _anchor(ts=95.0), now=100.0) == {}  # 5s, noise
    anchor = _anchor(ts=0.0, top={"name": "other-proc", "rss_kb": 9000000})
    state2 = _healthy_state(top={"name": "mnemos-mcp", "rss_kb": 11000000})
    assert "top_gb_h" not in soma_lib.compute_trends(state2, anchor, now=3600.0)  # top changed hands


def test_compute_trends_burst_window_floor():
    # a real 3G delta over 2 minutes must not extrapolate to a ~90G/h rate;
    # rates only compute once the window reaches SOMA_TREND_MIN_DT_S
    state = _healthy_state(mem={"MemTotal": 64000000, "MemAvailable": 37000000,
                                "SwapTotal": 0, "SwapFree": 0})
    assert soma_lib.compute_trends(state, _anchor(ts=0.0, avail_kb=40000000), now=120.0) == {}
    t = soma_lib.compute_trends(state, _anchor(ts=0.0, avail_kb=40000000), now=1200.0)
    assert round(t["mem_gb_h"], 1) == round(-3000000 / 1048576 / (1200 / 3600), 1)


def test_compute_trends_floor_clamped_below_anchor(monkeypatch):
    # a floor above the anchor refresh period would keep dt below it forever
    # (trends permanently silent); the floor clamps to 0.75 * anchor_s
    monkeypatch.setenv("SOMA_TREND_MIN_DT_S", "3600")
    monkeypatch.setenv("SOMA_TREND_ANCHOR_S", "1200")
    state = _healthy_state(mem={"MemTotal": 64000000, "MemAvailable": 37000000,
                                "SwapTotal": 0, "SwapFree": 0})
    assert soma_lib.compute_trends(state, _anchor(ts=0.0, avail_kb=40000000), now=1000.0) != {}


def test_roll_state_anchor_window():
    state = _healthy_state()
    prev = {"counters": {}, "anchor": _anchor(ts=1000.0)}
    kept = soma_lib.roll_state(prev, state, now=1300.0, anchor_s=600)
    assert kept["anchor"]["ts"] == 1000.0  # young anchor kept
    rolled = soma_lib.roll_state(prev, state, now=1700.0, anchor_s=600)
    assert rolled["anchor"]["ts"] == 1700.0  # aged anchor replaced
    future = soma_lib.roll_state({"anchor": _anchor(ts=9999.0)}, state, now=1700.0, anchor_s=600)
    assert future["anchor"]["ts"] == 1700.0  # clock skew resets anchor


def test_assess_drain_fill_grow_flags():
    state = _healthy_state(mem={"MemTotal": 64000000, "MemAvailable": 20000000,
                                "SwapTotal": 0, "SwapFree": 0})
    trends = {"mem_gb_h": -12.0, "mem_tte_h": 1.5,
              "disks": {"/": {"gb_h": 8.0, "ttf_h": 10.0}}, "top_gb_h": 0.7}
    a = soma_lib.assess(state, trends=trends)
    assert {"DRAIN", "FILL", "GROW"} <= a["flags"]


def test_assess_drain_needs_below_half_ram():
    state = _healthy_state()  # 36G of 64G available, above half
    a = soma_lib.assess(state, trends={"mem_gb_h": -30.0, "mem_tte_h": 1.0})
    assert "DRAIN" not in a["flags"]


def test_render_trend_annotations():
    state = _healthy_state(
        mem={"MemTotal": 64000000, "MemAvailable": 20000000, "SwapTotal": 0, "SwapFree": 0},
        disks=[{"mount": "/", "pct": 60.0, "free_kb": 100000000}],
        top={"name": "mnemos-mcp", "rss_kb": 11000000})
    trends = {"mem_gb_h": -12.0, "mem_tte_h": 1.5,
              "disks": {"/": {"gb_h": 8.0, "ttf_h": 10.0}}, "top_gb_h": 0.7}
    a = soma_lib.assess(state, trends=trends)
    line = soma_lib.render(state, a)
    assert "avail 31% (-12.0G/h, empty ~1.5h)(DRAIN)" in line
    assert "(+0.7G/h)(GROW)" in line
    assert "fill / +8.0G/h (full ~10h)(FILL)" in line


def test_line_for_mode_trend_integration(tmp_path):
    proc = _fake_proc(tmp_path, avail=40000000)
    assert _lfm("pressure", proc, now=0.0) is None  # baseline anchor
    later = tmp_path / "later"
    later.mkdir()
    proc2 = _fake_proc(later, avail=10000000)  # 28G drained, 9G left
    line = soma_lib.line_for_mode(
        "pressure", proc_root=str(proc2), mounts=[], services=[],
        hwmon_root=str(proc2 / "no-hwmon"), sys_root=str(proc2 / "no-sys"),
        state_dir=str(proc / "state"), now=3600.0)
    assert line and "(DRAIN)" in line


def test_should_pulse():
    assert soma_lib.should_pulse(set(), {"HOT"})                     # appeared
    assert not soma_lib.should_pulse({"HOT"}, {"HOT"})               # unchanged
    assert not soma_lib.should_pulse({"OOM"}, set())                 # acute consumed, not recovery
    assert soma_lib.should_pulse({"DISK"}, set())                    # chronic cleared
    assert soma_lib.should_pulse({"OOM", "DISK"}, {"DISK", "HOT"})   # HOT appeared
    assert not soma_lib.should_pulse({"OOM", "DISK"}, {"DISK"})      # only acute cleared


def _pulse(proc, **kw):
    return soma_lib.pulse_line(
        proc_root=str(proc), mounts=[], services=[],
        hwmon_root=str(proc / "no-hwmon"), sys_root=str(proc / "no-sys"),
        state_dir=str(proc.parent / "state"), **kw)


def test_pulse_transition_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("SOMA_PULSE_HOLD_S", "0")  # the gate itself; hold is covered in test_pulse.py
    healthy = tmp_path / "a"
    healthy.mkdir()
    _fake_proc(healthy)
    assert _pulse(healthy, now=0.0) is None  # healthy baseline, no transition

    swapping = tmp_path / "b"
    swapping.mkdir()
    _fake_proc(swapping, swap_total=2000000, swap_free=0)
    line = _pulse(swapping, now=10.0)
    assert line and "swap" in line  # SWAP appeared mid-turn

    assert _pulse(swapping, now=20.0) is None  # condition persists, no re-emission

    recovered = tmp_path / "c"
    recovered.mkdir()
    _fake_proc(recovered)
    line = _pulse(recovered, now=30.0)
    assert line and "swap 0" in line  # chronic condition cleared, one recovery line

    assert _pulse(recovered, now=40.0) is None  # healthy steady state, silent


def test_pulse_off(tmp_path, monkeypatch):
    monkeypatch.setenv("SOMA_PULSE", "off")
    proc = _fake_proc(tmp_path)
    assert _pulse(proc, now=0.0) is None


def test_disk_usage_normal(tmp_path):
    du = soma_lib.disk_usage([str(tmp_path)])
    assert du["numb"] == []
    assert len(du["mounts"]) == 1
    assert du["mounts"][0]["mount"] == str(tmp_path)
    assert 0.0 <= du["mounts"][0]["pct"] <= 100.0


def test_disk_usage_numb_limb(tmp_path, monkeypatch):
    import time as _time
    real_statvfs = os.statvfs

    def hanging_statvfs(path):
        if path == "/mnt/dead":
            _time.sleep(2.0)
        return real_statvfs(path)

    monkeypatch.setattr(soma_lib.os, "statvfs", hanging_statvfs)
    du = soma_lib.disk_usage([str(tmp_path), "/mnt/dead"], timeout_s=0.1)
    assert du["numb"] == ["/mnt/dead"]
    assert len(du["mounts"]) == 1  # the live mount still reports


def _fake_proc_tree(tmp_path, procs):
    for pid, comm, ppid, pages in procs:
        d = tmp_path / str(pid)
        d.mkdir()
        (d / "stat").write_text(f"{pid} ({comm}) S {ppid} 0 0 0 0 0 0\n")
        (d / "statm").write_text(f"1000 {pages} 10 1 0 100 0\n")
    return str(tmp_path)


def test_self_tree_rss_finds_harness_ancestor(tmp_path):
    root = _fake_proc_tree(tmp_path, [
        (50, "sshd", 1, 10),
        (100, "claude", 50, 500),
        (200, "mnemos-mcp", 100, 900),
        (300, "python3", 200, 30),
        (400, "chromium", 1, 4000),  # the world, not self
    ])
    own = soma_lib.self_tree_rss(root, self_pid=300)
    assert own["name"] == "claude"
    assert own["procs"] == 3
    assert own["rss_kb"] == int((500 + 900 + 30) * soma_lib.PAGE_KB)
    assert own["anon_kb"] == int((490 + 890 + 20) * soma_lib.PAGE_KB)


def test_self_tree_rss_fallback_to_parent(tmp_path):
    root = _fake_proc_tree(tmp_path, [
        (200, "bash", 1, 100),
        (300, "python3", 200, 30),
    ])
    own = soma_lib.self_tree_rss(root, self_pid=300)
    assert own["name"] == "bash"
    assert own["procs"] == 2


def test_self_tree_rss_unknown_pid(tmp_path):
    _fake_proc_tree(tmp_path, [(200, "bash", 1, 100)])
    assert soma_lib.self_tree_rss(str(tmp_path), self_pid=9999) is None


def test_assess_self_and_numb_flags():
    state = _healthy_state(
        self={"name": "claude", "rss_kb": 32000000, "procs": 4},  # half of 64G
        numb=["/mnt/nas"])
    a = soma_lib.assess(state)
    assert {"SELF", "NUMB"} <= a["flags"]
    assert a["self_pct"] == 50.0


def test_render_self_and_numb_segments():
    state = _healthy_state(
        self={"name": "claude", "rss_kb": 32000000, "procs": 4},
        numb=["/mnt/nas"])
    a = soma_lib.assess(state)
    line = soma_lib.render(state, a)
    assert "self claude[4] 30.5G(50.0%)(SELF)" in line
    assert "numb: /mnt/nas" in line


def test_read_jiffies(tmp_path):
    (tmp_path / "stat").write_text(
        "cpu  100 0 50 800 10 0 5 35 0 0\ncpu0 50 0 25 400 5 0 2 17 0 0\n")
    j = soma_lib.read_jiffies(str(tmp_path))
    assert j == {"steal": 35, "total": 1000}


def test_read_jiffies_missing(tmp_path):
    assert soma_lib.read_jiffies(str(tmp_path)) is None


def test_compute_trends_steal_pct():
    state = _healthy_state(jiffies={"steal": 1350, "total": 11000})
    anchor = _anchor(ts=0.0)
    anchor["jiffies"] = {"steal": 350, "total": 1000}
    t = soma_lib.compute_trends(state, anchor, now=3600.0)
    assert t["steal_pct"] == 10.0  # 1000 steal of 10000 total delta


def test_compute_trends_steal_guards_reset():
    state = _healthy_state(jiffies={"steal": 10, "total": 100})  # rebooted, counters lower
    anchor = _anchor(ts=0.0)
    anchor["jiffies"] = {"steal": 350, "total": 1000}
    assert "steal_pct" not in soma_lib.compute_trends(state, anchor, now=3600.0)


def test_assess_and_render_steal():
    state = _healthy_state()
    a = soma_lib.assess(state, trends={"steal_pct": 22.0})
    assert "STEAL" in a["flags"]
    line = soma_lib.render(state, a)
    assert "steal 22%(STEAL)" in line


def test_render_steal_hidden_when_negligible():
    state = _healthy_state()
    a = soma_lib.assess(state, trends={"steal_pct": 0.1})
    assert "STEAL" not in a["flags"]
    assert "steal" not in soma_lib.render(state, a)


# --- anonymous vs file-backed memory (mmap-heavy processes must not win the top slot) ---

def _fake_statm_procs(tmp_path, procs):
    for pid, name, resident, shared in procs:
        d = tmp_path / str(pid)
        d.mkdir()
        (d / "statm").write_text(f"{resident + 100} {resident} {shared} 1 0 200 0\n")
        (d / "comm").write_text(name + "\n")
    return str(tmp_path)


def test_top_rss_ranks_on_anon_not_resident(tmp_path):
    root = _fake_statm_procs(tmp_path, [
        (100, "seeder", 4000, 3900),   # 15.5G-style mmap'd torrent data, 100 pages private
        (200, "mnemos", 700, 0),       # the real consumer
    ])
    top = soma_lib.top_rss(root)
    assert top["name"] == "mnemos"
    assert top["rss_kb"] == int(700 * soma_lib.PAGE_KB)
    assert top["anon_kb"] == int(700 * soma_lib.PAGE_KB)


def test_top_rss_anon_clamped_nonnegative(tmp_path):
    root = _fake_statm_procs(tmp_path, [(100, "odd", 10, 100)])
    top = soma_lib.top_rss(root)
    assert top["anon_kb"] == 0
    assert top["rss_kb"] == int(10 * soma_lib.PAGE_KB)


def test_assess_top_and_self_use_anon():
    state = _healthy_state(
        top={"name": "seeder", "rss_kb": 32000000, "anon_kb": 200000},   # half of RAM resident, tiny private
        self={"name": "claude", "rss_kb": 30000000, "anon_kb": 1000000, "procs": 3})
    a = soma_lib.assess(state)
    assert "TOP" not in a["flags"]
    assert "SELF" not in a["flags"]
    assert abs(a["top_pct"] - 0.3125) < 1e-6
    assert abs(a["self_pct"] - 1.5625) < 1e-6


def test_assess_falls_back_to_resident_without_anon():
    a = soma_lib.assess(_healthy_state(top={"name": "legacy", "rss_kb": 32000000}))
    assert "TOP" in a["flags"]
    assert a["top_pct"] == 50.0


def test_render_mapped_note_only_when_divergent():
    state = _healthy_state(
        mem={"MemTotal": 32000000, "MemAvailable": 25000000, "SwapTotal": 0, "SwapFree": 0},
        top={"name": "seeder", "rss_kb": 16252928, "anon_kb": 178000},
        self={"name": "claude", "rss_kb": 8000000, "anon_kb": 1000000, "procs": 4})
    line = soma_lib.render(state, soma_lib.assess(state))
    assert "top seeder 174M(0.6%, 15.5G mapped)" in line
    assert "self claude[4] 977M(3.1%, 7.6G mapped)" in line
    state = _healthy_state(
        mem={"MemTotal": 32000000, "MemAvailable": 25000000, "SwapTotal": 0, "SwapFree": 0},
        top={"name": "mnemos", "rss_kb": 2900000, "anon_kb": 2850000},
        self={"name": "claude", "rss_kb": 4000000, "anon_kb": 3900000, "procs": 4})
    line = soma_lib.render(state, soma_lib.assess(state))
    assert "top mnemos 2.7G(8.9%)" in line
    assert "self claude[4] 3.7G(12.2%)" in line
    assert "mapped" not in line


def test_render_small_file_share_not_noted():
    # file part below the absolute floor is noise, not a mapping story
    state = _healthy_state(top={"name": "tiny", "rss_kb": 300000, "anon_kb": 100000})
    line = soma_lib.render(state, soma_lib.assess(state))
    assert "mapped" not in line


def test_snapshot_anchor_carries_anon():
    state = _healthy_state(top={"name": "mnemos", "pid": 5, "start": 9, "rss_kb": 2900000, "anon_kb": 2850000})
    anchor = soma_lib.snapshot_anchor(state, 0.0)
    assert anchor["top"] == {"name": "mnemos", "pid": 5, "start": 9, "rss_kb": 2900000, "anon_kb": 2850000}


def test_compute_trends_top_growth_on_anon():
    state = _healthy_state(top={"name": "seeder", "pid": 5, "start": 9, "rss_kb": 20000000, "anon_kb": 10000000})
    anchor = _anchor(ts=0.0, top={"name": "seeder", "pid": 5, "start": 9, "rss_kb": 9000000, "anon_kb": 9000000})
    t = soma_lib.compute_trends(state, anchor, now=3600.0)
    assert abs(t["top_gb_h"] - (1000000 / 1048576)) < 1e-6
