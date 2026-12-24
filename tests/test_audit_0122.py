"""The 0.12.2 follow-ups to the 0.12.1 audit: evaluator windows, unattributable prompts, a clean checkout."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
HOOKS = TESTS.parent / "hooks"
sys.path.insert(0, str(HOOKS))
from test_soma_ctx import _quiet_env, _run  # noqa: E402

_spec = importlib.util.spec_from_file_location("emission_eval_0122", TESTS.parent / "analyze-emission-behavior.py")
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)

T0 = datetime(2026, 6, 1, tzinfo=timezone.utc)
HUMAN = {"origin": {"kind": "human"}, "promptSource": "typed", "permissionMode": "default", "promptId": "p"}


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith("SOMA_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


# --- evaluator: a response window runs to the next typed prompt ----------------------------------

def _user(content, **extra):
    return dict({"type": "user", "isSidechain": False, "message": {"role": "user", "content": content}}, **extra)


def _said(text, command=None):
    content = [{"type": "text", "text": text}]
    if command:
        content.append({"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}})
    return {"type": "assistant", "message": {"role": "assistant", "content": content}}


def _tool_result(**extra):
    return _user([{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
                 toolUseResult={"stdout": "ok"}, sourceToolAssistantUUID="u", promptId="p", **extra)


def _queued(prompt, mode="prompt", **extra):
    return {"type": "attachment", "isSidechain": False,
            "attachment": dict({"type": "queued_command", "prompt": prompt, "commandMode": mode}, **extra)}


def _evaluate(tmp_path, entries, *flags, src="state"):
    d = tmp_path / "projects" / "p"
    d.mkdir(parents=True)
    rows = [json.dumps(dict(e, sessionId="s", timestamp=(T0 + timedelta(seconds=off)).isoformat()))
            for off, e in entries]
    (d / "s.jsonl").write_text("\n".join(rows) + "\n")
    ems = [{"ts": T0, "flags": list(flags), "src": src, "sid": "s"}, {"ts": T0, "flags": [], "src": src, "sid": "s"}]
    return ev.evaluate(ems, tmp_path / "projects", 600)["DISK"]


NOT_PROMPTS = {
    "tool_result": _tool_result(),
    "bare_tool_result": _user([{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]),
    "tool_result_with_text": _user([{"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
                                    {"type": "text", "text": "note"}]),
    "meta": _user("Stop hook feedback: go on", isMeta=True),
    "skill_body": _user([{"type": "text", "text": "Skill text"}], isMeta=True, sourceToolUseID="t1"),
    "peer_message": _user("hello", isMeta=True, origin={"kind": "peer", "from": "x"}, promptSource="system"),
    "task_notification": _user("<task-notification>done</task-notification>",
                               origin={"kind": "task-notification"}, promptSource="system"),
    "old_task_notification": _user("<task-notification>done</task-notification>"),
    "old_reminder": _user([{"type": "text", "text": "<system-reminder>x</system-reminder>"}]),
    "compact_summary": _user("Summary", isCompactSummary=True, isVisibleInTranscriptOnly=True),
    "local_command": _user("<command-name>/model</command-name>"),
    "local_command_output": _user("<local-command-stdout>ok</local-command-stdout>"),
    "shell_escape": _user("<bash-input>ls</bash-input>"),
    "interrupt": _user([{"type": "text", "text": "[Request interrupted by user for tool use]"}]),
    "sidechain": _user("subagent task", isSidechain=True, agentId="a"),
    "empty": _user([]),
    "queued_notification": _queued("<task-notification>done</task-notification>", "task-notification",
                                   origin={"kind": "task-notification"}),
    "queued_peer": _queued("hello", origin={"kind": "peer"}, isMeta=True),
    "queued_without_origin": _queued("<system-reminder>x</system-reminder>"),
    "other_attachment": {"type": "attachment", "attachment": {"type": "hook_success", "content": "x"}},
}
PROMPTS = {
    "typed": _user("next", **HUMAN),
    "typed_blocks": _user([{"type": "text", "text": "next"}], **HUMAN),
    "image_only": _user([{"type": "image", "source": {}}], **HUMAN),
    "typed_with_a_tag": _user("<task-notification> what is this?", **HUMAN),
    "queued_mid_turn": _queued("next", origin={"kind": "human"}),
    "queued_blocks": _queued([{"type": "text", "text": "next"}], origin={"kind": "human"}),
    "without_origin": _user("next"),
    "blocks_without_origin": _user([{"type": "text", "text": "next"}]),
    "skill_command": _user("<command-message>x</command-message>\n<command-name>/x</command-name>"),
}


@pytest.mark.parametrize("kind", NOT_PROMPTS)
def test_window_stays_open_past_an_entry_nobody_typed(tmp_path, kind):
    s = _evaluate(tmp_path, [(5, _said("looking", "ls")), (6, NOT_PROMPTS[kind]),
                             (9, _said("the disk is full", "df -h"))], "DISK")
    assert (s["acknowledged"], s["acted"], s["latencies"]) == (1, 1, [1 + 1])
    assert s["control"] == {"emissions": 1, "acknowledged": 1, "acted": 1}


@pytest.mark.parametrize("kind", PROMPTS)
def test_window_closes_at_a_typed_prompt(tmp_path, kind):
    s = _evaluate(tmp_path, [(5, _said("looking", "ls")), (6, _tool_result()), (7, PROMPTS[kind]),
                             (9, _said("the disk is full", "df -h"))], "DISK")
    assert (s["acknowledged"], s["acted"]) == (0, 0)
    assert s["control"] == {"emissions": 1, "acknowledged": 0, "acted": 0}


@pytest.mark.parametrize("src,offset,counted", [("state", 0.5, 1), ("state", 60, 0), ("pulse", 0.5, 0)])
def test_only_the_prompt_a_line_came_with_is_passed_over(tmp_path, src, offset, counted):
    s = _evaluate(tmp_path, [(offset, _user("prompt", **HUMAN)), (offset + 5, _said("the disk is full"))],
                  "DISK", src=src)
    assert s["acknowledged"] == counted and s["windows_with_activity"] == counted


def test_a_second_prompt_right_after_the_line_closes_the_window(tmp_path):
    s = _evaluate(tmp_path, [(-1, _user("prompt", **HUMAN)), (3, _user("another", **HUMAN)),
                             (8, _said("the disk is full"))], "DISK")
    assert (s["acknowledged"], s["windows_with_activity"]) == (0, 0)


# --- SO-007, the prompt hook ---------------------------------------------------------------------

UNATTRIBUTABLE = ["not json", '{"session_id": "s1", "prom', "[1]", "{}", '{"session_id": 5}', '{"session_id": "/"}']


def _self_env(tmp_path, **over):
    return _quiet_env(tmp_path / "st", **dict({"SOMA_MODE": "always", "SOMA_SELF_RSS_PCT": "0.000001",
                                              "SOMA_LOG": "1"}, **over))


@pytest.mark.parametrize("stdin", UNATTRIBUTABLE)
def test_unattributable_prompt_prints_the_host_only(tmp_path, stdin):
    r = _run(HOOKS / "soma-state.py", stdin, _self_env(tmp_path))
    assert r.returncode == 0 and r.stderr == ""
    assert r.stdout.startswith("[system-state] mem ") and "load " in r.stdout
    assert not [w for w in ("self", "ctx", "peers", "HEAD", "bg ", "compact") if w in r.stdout], r.stdout
    assert not [p.name for p in (tmp_path / "st").iterdir() if p.is_dir()]
    rec = json.loads((tmp_path / "st" / "soma-log.jsonl").read_text())
    assert rec.get("sid") is None and "SELF" not in rec["flags"]


def test_a_payload_without_a_session_lends_no_transcript(tmp_path):
    t = tmp_path / "t.jsonl"
    t.write_text(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 500000}}}) + "\n")
    pay = {"transcript_path": str(t), "cwd": str(tmp_path)}
    env = _self_env(tmp_path)
    assert "ctx 500k" in _run(HOOKS / "soma-state.py", json.dumps(dict(pay, session_id="s1")), env).stdout
    assert "ctx" not in _run(HOOKS / "soma-state.py", json.dumps(pay), env).stdout


def test_own_processes_alone_do_not_force_an_unattributable_line(tmp_path):
    env = _self_env(tmp_path, SOMA_MODE="pressure")
    assert _run(HOOKS / "soma-state.py", "not json", env).stdout == ""
    assert "(SELF)" in _run(HOOKS / "soma-state.py", "", env).stdout


@pytest.mark.parametrize("stdin", ["", " \n"])
def test_a_manual_run_keeps_its_own_processes(tmp_path, stdin):
    assert "self " in _run(HOOKS / "soma-state.py", stdin, _self_env(tmp_path)).stdout


# --- the checkout stays clean --------------------------------------------------------------------

@pytest.mark.parametrize("where,code", [("ROOT", 1), ("tmp_path", 0)])
def test_a_directory_left_in_the_checkout_fails_the_run(tmp_path, where, code):
    tests = tmp_path / "repo" / "tests"
    tests.mkdir(parents=True)
    shutil.copy(TESTS / "conftest.py", tests)
    (tests / "test_x.py").write_text(
        "import tempfile\nfrom conftest import ROOT\n"
        f"def test_x(tmp_path):\n    tempfile.mkdtemp(dir={where})\n")
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tests),
                        "--basetemp", str(tmp_path / "bt"), "--rootdir", str(tmp_path / "repo")],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == code, r.stdout + r.stderr
    assert ("the test run left ['tmp" in r.stdout) is bool(code)
