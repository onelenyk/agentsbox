"""omp --mode rpc transport: host tools, final result, usage, errors, timeouts."""
import os
import pathlib
import sys

import pytest

from core import sessions, store
from core.launcher import launch_agent
from core.runners import add_runner

FAKE_OMP = r'''#!{python}
import json, sys, time
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n"); sys.stdout.flush()
mode = "normal"
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--fake-mode" and i + 1 < len(args):
        mode = args[i + 1]
send({{"type": "ready", "protocolVersion": 1, "supportedProtocolVersions": [1]}})
for line in sys.stdin:
    frame = json.loads(line)
    kind = frame.get("type")
    if kind == "set_host_tools":
        send({{"type": "response", "id": frame.get("id"), "command": "set_host_tools",
               "success": True, "data": {{"toolNames": [t["name"] for t in frame.get("tools", [])]}}}})
    elif kind == "prompt":
        if mode == "hang":
            time.sleep(30)
            continue
        send({{"type": "response", "id": frame.get("id"), "command": "prompt", "success": True}})
        if mode == "error":
            send({{"type": "prompt_result", "id": frame.get("id"), "status": "error",
                   "agentInvoked": True, "sessionSettled": True,
                   "error": {{"message": "provider down", "code": "cost_cap"}}}})
            continue
        send({{"type": "message_end", "messageId": "m1",
               "message": {{"role": "assistant", "content": [{{"type": "text", "text": "working"}}],
                           "provider": "volum3", "model": "fast",
                           "usage": {{"input": 10, "output": 2, "reasoningTokens": 1,
                                      "cacheRead": 3, "cacheWrite": 0, "cost": 0.01}}}}}})
        send({{"type": "host_tool_call", "id": "h1", "toolCallId": "c1",
               "toolName": "comment", "arguments": {{"text": "hello from fake omp"}}}})
        for reply in sys.stdin:
            got = json.loads(reply)
            if got.get("type") == "host_tool_result":
                send({{"type": "message_end", "messageId": "m2",
                       "message": {{"role": "assistant", "content": [{{"type": "text", "text": "final answer"}}],
                                   "usage": {{"input": 3, "output": 1}}}}}})
                send({{"type": "prompt_result", "id": frame.get("id"), "status": "completed",
                       "agentInvoked": True, "sessionSettled": True}})
                break
        break
'''


def _setup(tmp_path, mode="normal"):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    out = pathlib.Path(os.environ["WORKSPACE_ROOT"]) / "runs" / "omp-run" / "resources" / "engineer"
    out.mkdir(parents=True, exist_ok=True)
    binary = tmp_path / "fake-omp"
    binary.write_text(FAKE_OMP.format(python=sys.executable))
    binary.chmod(0o755)
    add_runner(f"fake-omp-{mode}", str(binary), runner_type="omp",
               extra_args=["--fake-mode", mode])
    return str(worktree), str(out)


def _session(task_id):
    sessions.mint(task_id, "engineer", kind="worker")
    token = next(t for t, s in sessions._SESSIONS.items() if s.get("task_id") == task_id)
    return sessions.resolve(token)


@pytest.fixture(autouse=True)
def _no_sandbox(monkeypatch):
    monkeypatch.setenv("SISYPHUS_SANDBOX", "0")
    monkeypatch.setenv("SISYPHUS_SANDBOX_REQUIRE", "0")


@pytest.mark.asyncio
async def test_host_tool_round_trip_and_final_result(db_path, tmp_path):
    task = store.create_task("goal", repo="")
    session = _session(task["id"])
    worktree, out = _setup(tmp_path)
    res = await launch_agent({"name": "omp"}, "do it", worktree, out,
                             timeout=10, idle_timeout=5, step_id=f"{task['id']}-engineer",
                             runner_name="fake-omp-normal", tool_session=session)
    assert res.status == "completed"
    assert res.usage["steps"] == 2
    assert res.usage["input_tokens"] == 13
    assert res.usage["output_tokens"] == 3
    assert res.usage["cost"] == 0.01
    assert res.usage["provider"] == "volum3"
    assert res.model == "volum3/fast"
    assert res.summary == "final answer"
    notes = [m for m in store.get_thread(task["id"]) if m["author"] == "engineer"]
    assert notes and "hello from fake omp" in notes[0]["text"]


@pytest.mark.asyncio
async def test_prompt_error_is_structured(db_path, tmp_path):
    task = store.create_task("goal", repo="")
    session = _session(task["id"])
    worktree, out = _setup(tmp_path, "error")
    res = await launch_agent({"name": "omp"}, "do it", worktree, out,
                             timeout=10, idle_timeout=5, step_id=f"{task['id']}-engineer",
                             runner_name="fake-omp-error", tool_session=session)
    assert res.status == "error"
    assert "provider down" in res.error and "cost_cap" in res.error


@pytest.mark.asyncio
async def test_cancel_returns_cancelled(db_path, tmp_path):
    task = store.create_task("goal", repo="")
    session = _session(task["id"])
    worktree, out = _setup(tmp_path, "hang")
    import asyncio
    cancel = asyncio.Event()
    asyncio.get_running_loop().call_later(0.3, cancel.set)
    res = await launch_agent({"name": "omp"}, "do it", worktree, out,
                             timeout=30, idle_timeout=10, step_id=f"{task['id']}-engineer",
                             runner_name="fake-omp-hang", tool_session=session,
                             cancel_event=cancel)
    assert res.status == "cancelled"


@pytest.mark.asyncio
async def test_idle_timeout_kills_silent_rpc(db_path, tmp_path):
    task = store.create_task("goal", repo="")
    session = _session(task["id"])
    worktree, out = _setup(tmp_path, "hang")
    res = await launch_agent({"name": "omp"}, "do it", worktree, out,
                             timeout=30, idle_timeout=1, step_id=f"{task['id']}-engineer",
                             runner_name="fake-omp-hang", tool_session=session)
    assert res.status == "timeout"
    assert "idle timeout" in res.error
