"""Drive one `omp --mode rpc` session over newline-delimited JSON stdio."""
import asyncio
import json
import time
import uuid

# Every tool the host registers is a Sisyphus tool; an empty MCP filter keeps
# the user's own MCP servers out of a worker's roster.
_NO_MCP = "__sisyphus_none__"


def session_id(step_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"sisyphus:{step_id}"))


def build_argv(binary, extra_args=(), *, model="", session_dir="", session_id=""):
    args = [binary, "--mode", "rpc", "--no-ui", "--auto-approve",
            "--no-extensions", "--no-skills", "--only-mcp", _NO_MCP]
    if model:
        args += ["--model", model]
    if session_id:
        args += ["--session-id", session_id]
    if session_dir:
        args += ["--session-dir", session_dir]
    return args + list(extra_args or ())


def host_tools(tools: list) -> list:
    """Agent-MCP tool definitions -> omp host tool definitions."""
    return [{"name": t["name"], "description": t["description"],
             "parameters": t.get("inputSchema") or {"type": "object"}}
            for t in tools]


def _text(message: dict) -> str:
    return "\n".join(b.get("text", "") for b in (message.get("content") or [])
                     if isinstance(b, dict) and b.get("type") == "text").strip()


def _add_usage(acc: dict, usage: dict, message: dict = None) -> None:
    if not isinstance(usage, dict):
        return
    cost = usage.get("cost")
    if isinstance(cost, dict):
        cost = cost.get("total", 0)
    acc["steps"] += 1
    acc["input_tokens"] += int(usage.get("input", usage.get("inputTokens", 0)) or 0)
    acc["output_tokens"] += int(usage.get("output", usage.get("outputTokens", 0)) or 0)
    acc["reasoning_tokens"] += int(usage.get("reasoningTokens", 0) or 0)
    acc["cache_read"] += int(usage.get("cacheRead", 0) or 0)
    acc["cache_write"] += int(usage.get("cacheWrite", 0) or 0)
    acc["cost"] += float(cost or 0)
    if message:
        provider = message.get("provider") or ""
        model = message.get("model") or ""
        if provider:
            acc["provider"] = provider
        if model:
            acc["model"] = (f"{provider}/{model}" if provider and "/" not in model
                            else model)


def usage_dict(acc: dict) -> dict:
    if not acc.get("steps"):
        return {}
    out = dict(acc)
    out["total_tokens"] = out["input_tokens"] + out["output_tokens"] + out["reasoning_tokens"]
    return out


async def drive(proc, prompt, tools, call_tool, *, timeout=None, idle_timeout=None,
                cancel_event=None, on_output=None) -> dict:
    """Run one prompt in an already-started omp RPC process.

    Returns {status, error, raw_stdout, final_text, usage}. The process is left
    running for the caller to close; protocol failures never raise."""
    started = time.monotonic()
    last = started
    raw, final_text, acc = [], "", {
        "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
        "cache_read": 0, "cache_write": 0, "cost": 0.0, "steps": 0,
        "model": "", "provider": "",
    }
    seen_usage = set()
    reader = None

    async def send(obj):
        proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
        await proc.stdin.drain()

    async def next_frame():
        nonlocal last, reader
        reader = asyncio.create_task(proc.stdout.readline())
        while True:
            now = time.monotonic()
            if cancel_event is not None and cancel_event.is_set():
                reader.cancel()
                return None, "cancelled", "stopped by a human"
            remaining = []
            if timeout is not None:
                remaining.append(started + timeout - now)
            if idle_timeout is not None:
                remaining.append(last + idle_timeout - now)
            if remaining and min(remaining) <= 0:
                reader.cancel()
                if timeout is not None and now - started >= timeout:
                    return None, "timeout", f"Agent exceeded {timeout}s timeout"
                return None, "timeout", f"Agent exceeded {idle_timeout}s idle timeout — no output"
            try:
                done, _ = await asyncio.wait(
                    {reader}, timeout=min(remaining) if remaining else None)
            except asyncio.CancelledError:
                reader.cancel()
                raise
            if reader not in done:
                continue
            try:
                line = reader.result()
            except Exception as exc:  # noqa: BLE001
                return None, "error", f"omp RPC read failed: {exc}"
            if not line:
                return None, "error", "omp exited before completing the prompt"
            last = time.monotonic()
            if on_output is not None:
                on_output()
            text = line.decode("utf-8", errors="replace").strip()
            raw.append(text)
            try:
                return json.loads(text), None, None
            except ValueError:
                return {"type": "_invalid"}, None, None

    def result(status, error=None):
        return {"status": status, "error": error, "raw_stdout": "\n".join(raw),
                "final_text": final_text, "usage": usage_dict(acc)}

    try:
        while True:
            frame, status, err = await next_frame()
            if status:
                if status == "cancelled":
                    try:
                        await send({"id": "abort", "type": "abort"})
                    except Exception:
                        pass
                return result(status, err)
            if frame.get("type") == "ready":
                break
        if tools:
            await send({"id": "tools", "type": "set_host_tools",
                        "tools": host_tools(tools)})
        await send({"id": "prompt", "type": "prompt", "message": prompt})
        awaiting_settle = False
        while True:
            frame, status, err = await next_frame()
            if status:
                if status == "cancelled":
                    try:
                        await send({"id": "abort", "type": "abort"})
                    except Exception:
                        pass
                return result(status, err)
            kind = frame.get("type")
            if kind == "host_tool_call":
                try:
                    response = call_tool(frame.get("toolName", ""),
                                         frame.get("arguments") or {})
                except Exception as exc:  # noqa: BLE001
                    response = {"error": str(exc)}
                reply = {"type": "host_tool_result", "id": frame.get("id"),
                         "result": {"content": [{"type": "text",
                                                 "text": json.dumps(response, ensure_ascii=False)}]}}
                if isinstance(response, dict) and "error" in response:
                    reply["isError"] = True
                await send(reply)
            elif kind == "extension_ui_request":
                if frame.get("method") in ("select", "confirm", "input", "editor", "form", "ask"):
                    await send({"type": "extension_ui_response",
                                "id": frame.get("id"), "cancelled": True})
            elif kind == "response":
                if frame.get("id") in ("tools", "prompt") and not frame.get("success"):
                    return result("error", frame.get("error") or f"{frame.get('command')} failed")
                if (frame.get("id") == "prompt"
                        and (frame.get("data") or {}).get("agentInvoked") is False):
                    return result("completed")
            elif kind == "message_end":
                message = frame.get("message") or {}
                if message.get("role") == "assistant":
                    text = _text(message)
                    if text:
                        final_text = text
                    key = frame.get("messageId") or message.get("timestamp")
                    if key is None or key not in seen_usage:
                        if key is not None:
                            seen_usage.add(key)
                        _add_usage(acc, message.get("usage") or {}, message)
            elif kind == "prompt_result":
                if frame.get("status") != "completed":
                    error = frame.get("error") or {}
                    if isinstance(error, dict):
                        msg = error.get("message") or frame.get("status")
                        if error.get("code"):
                            msg = f"{msg} ({error['code']})"
                    else:
                        msg = str(error) or frame.get("status")
                    return result("error", msg)
                if frame.get("sessionSettled", True):
                    return result("completed")
                awaiting_settle = True
            elif kind == "session_settled" and awaiting_settle:
                return result("completed")
    finally:
        if reader is not None and not reader.done():
            reader.cancel()
