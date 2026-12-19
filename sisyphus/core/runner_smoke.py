"""Runner smoke test — prove omp can answer and call one host tool end to end."""
import asyncio
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

DEFAULT_TIMEOUT = 120
STAGES = ("binary", "spawn", "output", "tool_call")


def _result(ok, stage, detail="", **extra):
    out = {"ok": ok, "stage": stage, "detail": detail}
    out.update(extra)
    return out


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


async def _smoke_omp(runner, binary, workdir, result_path, timeout, started):
    from . import egress, omp_rpc, sandbox
    from .config import worker_env
    from .launcher import _without_host_session
    from .runner_detect import path_with_install_dirs

    args = omp_rpc.build_argv(binary, json.loads(runner.get("extra_args") or "[]"),
                              model=runner.get("model") or "") + ["--no-session"]
    env = _without_host_session(dict(os.environ))
    env.update(worker_env() or {})
    env["PATH"] = path_with_install_dirs(env.get("PATH", ""))
    try:
        env.update(await egress.worker_env())
    except Exception as exc:  # noqa: BLE001
        return _result(False, "spawn", f"egress proxy failed: {exc}",
                       duration_ms=_ms(started), tool_called=False)
    if sandbox.enabled():
        args = sandbox.wrap(args, workdir, workdir)
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, cwd=workdir, env=env, limit=16 * 1024 * 1024)
    except Exception as exc:  # noqa: BLE001
        return _result(False, "spawn", f"could not start {binary!r}: {exc}",
                       duration_ms=_ms(started), tool_called=False)

    def call_tool(name, arguments):
        if name == "report":
            Path(result_path).write_text(json.dumps(arguments or {}))
            return {"ok": True}
        return {"error": f"unknown tool {name!r}"}

    tools = [{"name": "report", "description": "Report smoke status.",
              "inputSchema": {"type": "object", "properties": {"status": {"type": "string"}}}}]
    try:
        res = await omp_rpc.drive(
            proc, 'Call the tool report with status="ok". Make exactly one tool call and stop.',
            tools, call_tool, timeout=timeout)
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=3)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
    if res["status"] != "completed":
        return _result(False, "output", res["error"] or res["status"],
                       duration_ms=_ms(started), tool_called=False)
    if not os.path.exists(result_path):
        return _result(False, "tool_call", "omp ran but never called report",
                       duration_ms=_ms(started), tool_called=False)
    return _result(True, "tool_call", "called report", duration_ms=_ms(started), tool_called=True)


async def smoke_test(runner: dict, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Run one probe against *runner* and report the first stage that failed."""
    from . import runner_profiles
    from .runner_detect import resolve as resolve_binary

    started = time.monotonic()
    try:
        runner_profiles.normalize_type(runner)
    except runner_profiles.UnsupportedRunner as exc:
        return _result(False, "binary", str(exc), duration_ms=0, tool_called=False)
    binary = resolve_binary(runner.get("binary", "")) or runner.get("binary", "")
    if not binary or not (os.path.isabs(binary) and os.path.exists(binary)):
        if not shutil.which(binary or ""):
            return _result(False, "binary",
                           f"binary {runner.get('binary')!r} not found in PATH or the usual install dirs",
                           duration_ms=0, tool_called=False)
    workdir = tempfile.mkdtemp(prefix="sisyphus-smoke-")
    result_path = os.path.join(workdir, "called.json")
    try:
        return await _smoke_omp(runner, binary, workdir, result_path, timeout, started)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


async def smoke_test_by_name(name: str = "", timeout: int = DEFAULT_TIMEOUT) -> dict:
    from .runners import resolve_runner
    runner = resolve_runner(name)
    if not runner:
        return _result(False, "binary", "no runner configured", duration_ms=0, tool_called=False)
    res = await smoke_test(runner, timeout=timeout)
    res["runner"] = runner.get("name", "")
    return res
