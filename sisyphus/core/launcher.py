"""Agent launcher — run one worker/decider through `omp --mode rpc`."""
import asyncio
import json
import logging
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

OUTPUT_SIZE_CAP = 10 * 1024 * 1024
GRACEFUL_KILL_TIMEOUT = 5

WORKSPACE_ROOT = os.environ.get("WORKSPACE_ROOT", "/workspace")
RUNS_DIR = Path(WORKSPACE_ROOT) / "runs"


def save_agent_log(run_id: str, step_id: str, content: str) -> str:
    """Save agent stdout/stderr to the run's logs directory."""
    log_dir = RUNS_DIR / run_id / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{step_id}.log"
    log_path.write_text(content, encoding="utf-8")
    return str(log_path)


@dataclass
class AgentResult:
    status: str
    summary: str = ""
    error: Optional[str] = None
    duration_ms: float = 0
    raw_stdout: str = ""
    raw_stderr: str = ""
    usage: Optional[dict] = None
    model: str = ""


def _derive_run_id(output_dir: str) -> str:
    p = Path(output_dir)
    parts = list(p.parts)
    try:
        res_idx = parts.index("resources")
        if res_idx > 0:
            return parts[res_idx - 1]
    except ValueError:
        pass
    if len(parts) >= 2 and parts[-2] == "runs":
        return parts[-1]
    return p.name if p.name else "unknown"


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=GRACEFUL_KILL_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()


async def _read_stream(stream: asyncio.StreamReader, buf: bytearray, activity: dict,
                       cap: int, on_output=None) -> None:
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        now = time.monotonic()
        if on_output is not None and now - activity.get("told", 0.0) >= 1.0:
            activity["told"] = now
            try:
                on_output()
            except Exception:  # noqa: BLE001
                logger.exception("progress callback failed")
        activity["ts"] = now
        if len(buf) < cap:
            buf.extend(chunk[: cap - len(buf)])


_HOST_SESSION_PREFIXES = ("SUPERSET_",)


def _without_host_session(env: dict) -> dict:
    from .credentials import worker_strip
    drop = set(worker_strip())
    return {k: v for k, v in env.items()
            if not k.startswith(_HOST_SESSION_PREFIXES) and k not in drop}


async def _run_omp_rpc(proc, prompt, tool_session, timeout, idle_timeout,
                       cancel_event, on_output):
    """Drive an RPC process; returns (status, error, stdout, stderr, usage, final_text)."""
    from . import omp_rpc

    tools, call_tool = [], lambda name, args: {"error": "no tools registered"}
    if tool_session:
        from web import agent_mcp
        tools = agent_mcp._tools_for_agent(tool_session["role"])
        call_tool = lambda name, args: agent_mcp.call_tool(tool_session, name, args)
    stderr_buf, activity = bytearray(), {"ts": time.monotonic()}
    err_task = asyncio.create_task(
        _read_stream(proc.stderr, stderr_buf, activity, OUTPUT_SIZE_CAP, on_output))
    try:
        res = await omp_rpc.drive(
            proc, prompt, tools, call_tool, timeout=timeout,
            idle_timeout=idle_timeout, cancel_event=cancel_event, on_output=on_output)
    except BaseException:
        await _terminate_process(proc)
        err_task.cancel()
        raise
    try:
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass
        if res["status"] == "completed":
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except asyncio.TimeoutError:
                await _terminate_process(proc)
        else:
            await _terminate_process(proc)
        try:
            await asyncio.wait_for(err_task, timeout=1)
        except Exception:
            err_task.cancel()
        return (res["status"], res["error"],
                res["raw_stdout"].encode("utf-8"),
                bytes(stderr_buf), res.get("usage") or {},
                res.get("final_text") or "")
    except BaseException:
        err_task.cancel()
        raise


async def launch_agent(
    agent_def: dict,
    prompt: str,
    worktree_path: str,
    output_dir: str,
    timeout: Optional[int] = None,
    idle_timeout: Optional[int] = None,
    cancel_event: Optional[asyncio.Event] = None,
    runner_name: Optional[str] = None,
    step_id: str = "",
    model_override: Optional[str] = None,
    tool_session: Optional[dict] = None,
    on_output=None,
) -> AgentResult:
    """Spawn omp in RPC mode for one session, enforce limits, capture the result."""
    from . import runner_profiles
    from .runners import get_runner_by_name, get_default_runner

    if runner_name:
        runner = get_runner_by_name(runner_name)
    else:
        runner = get_runner_by_name(agent_def.get("runner", ""))
    if not runner:
        runner = get_default_runner()
    if not runner:
        runner = {"binary": "omp", "type": "omp", "model": "",
                  "api_key_env": "", "base_url": "", "extra_args": "[]"}

    try:
        runner_profiles.normalize_type(runner)
    except runner_profiles.UnsupportedRunner as e:
        return AgentResult(status="error", error=str(e))

    from .runner_detect import resolve as _resolve_binary
    binary = _resolve_binary(runner["binary"]) or runner["binary"]
    if not (os.path.isabs(binary) and os.path.exists(binary)) and shutil.which(binary) is None:
        return AgentResult(
            status="error",
            error=f"Runner binary '{binary}' not found. Check runner config or install it.",
        )
    extra_args = json.loads(runner.get("extra_args", "[]") or "[]")

    start_time = time.monotonic()
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    env = _without_host_session(dict(os.environ))
    from .config import worker_env as _worker_env, worker_env_rejected
    extras = _worker_env()
    if extras:
        env.update(extras)
        logger.info("worker env: applied %s from config", ", ".join(sorted(extras)))
    for name in worker_env_rejected():
        logger.warning("worker_env: ignoring %r — the daemon owns that variable", name)

    from .runner_detect import path_with_install_dirs
    env["PATH"] = path_with_install_dirs(env.get("PATH", ""))
    env["WORKSPACE_ROOT"] = str(output_path / "wsroot")
    Path(env["WORKSPACE_ROOT"]).mkdir(parents=True, exist_ok=True)
    env["SISYPHUS_OUTPUT_DIR"] = str(output_dir)
    env["SISYPHUS_WORKTREE"] = str(worktree_path)
    from .db import DB_PATH as _daemon_db
    env["SISYPHUS_DB_PROTECT"] = _daemon_db
    if model_override or runner.get("model"):
        env["SISYPHUS_MODEL"] = model_override or runner["model"]
    env.update(runner_profiles.build_env("omp", runner))
    env.update(agent_def.get("opencode_config", {}).get("env", {}))

    from . import omp_rpc
    step = step_id or output_path.name
    session_dir = str(Path(WORKSPACE_ROOT) / "omp_sessions" / step)
    Path(session_dir).mkdir(parents=True, exist_ok=True)
    model = model_override or runner.get("model", "")
    args = omp_rpc.build_argv(binary, extra_args, model=model,
                              session_dir=session_dir,
                              session_id=omp_rpc.session_id(step))
    child_argv = list(args)

    from . import sandbox
    unconfined = sandbox.unconfined_reason()
    if unconfined is None:
        args = sandbox.wrap(args, str(worktree_path), str(output_dir))
    elif sandbox.required():
        logger.error("refusing to launch unconfined: %s", unconfined)
        return AgentResult(status="error",
                           error=f"sandbox is required but unavailable — {unconfined}")
    else:
        logger.warning("worker runs unconfined: %s", unconfined)

    from . import egress
    try:
        env.update(await egress.worker_env())
    except Exception as e:  # noqa: BLE001
        logger.error("failed to start egress proxy: %s", e)
        return AgentResult(status="error", error=f"failed to start egress proxy — {e}")

    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            limit=16 * 1024 * 1024,
            cwd=str(worktree_path) if worktree_path and worktree_path != "/tmp" else None,
        )
    except FileNotFoundError:
        return AgentResult(
            status="error",
            error=f"Runner binary '{binary}' not found. Check runner config or install it.",
        )
    except Exception as e:
        return AgentResult(status="error",
                           error=f"Failed to spawn '{binary}' process: {e}")

    from . import orphans
    orphans.record(proc.pid, child_argv, worktree=str(worktree_path),
                   output_dir=str(output_dir), step_id=step,
                   runner=runner.get("name", "") if isinstance(runner, dict) else "")
    omp_usage, final_text = {}, ""
    try:
        try:
            status, err, stdout, stderr, omp_usage, final_text = await _run_omp_rpc(
                proc, prompt, tool_session, timeout, idle_timeout,
                cancel_event, on_output)
        except Exception as e:
            try:
                proc.kill()
                await proc.wait()
            except Exception as kill_exc:
                logger.debug("Failed to kill process after communication error: %s", kill_exc)
            duration = (time.monotonic() - start_time) * 1000
            return AgentResult(status="error", duration_ms=duration, error=str(e))
    finally:
        orphans.release(proc.pid, still_running=proc.returncode is None)

    duration = (time.monotonic() - start_time) * 1000
    stdout_str = stdout.decode("utf-8", errors="replace") if stdout else ""
    stderr_str = stderr.decode("utf-8", errors="replace") if stderr else ""
    run_id = _derive_run_id(output_dir)
    try:
        save_agent_log(run_id, step,
                       f"=== STDOUT ===\n{stdout_str}\n=== STDERR ===\n{stderr_str}")
    except Exception as e:  # noqa: BLE001
        logger.debug("Failed to save agent log for run %s step %s: %s", run_id, step, e)

    usage = omp_usage or {}
    model = (model_override or (runner.get("model", "") if isinstance(runner, dict) else "")
             or (usage or {}).get("model", ""))
    if status == "error":
        return AgentResult(status="error", duration_ms=duration, error=err,
                           raw_stdout=stdout_str, raw_stderr=stderr_str,
                           usage=usage, model=model, summary=final_text)
    if status == "cancelled":
        return AgentResult(status="cancelled", duration_ms=duration, usage=usage,
                           model=model, summary=final_text)
    if status == "timeout":
        return AgentResult(status="timeout", duration_ms=duration, error=err,
                           usage=usage, model=model, summary=final_text)
    return AgentResult(status="completed", duration_ms=duration,
                       raw_stdout=stdout_str, raw_stderr=stderr_str,
                       usage=usage, model=model, summary=final_text)
