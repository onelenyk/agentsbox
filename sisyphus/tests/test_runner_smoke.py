"""Runner smoke — an omp RPC probe that reports the first failed stage."""
import asyncio
import json
import sys

import pytest

from core import runner_smoke

FAKE = r'''#!{python}
import json, sys, time
def send(o): sys.stdout.write(json.dumps(o)+"\n"); sys.stdout.flush()
mode = "normal"
for i, a in enumerate(sys.argv):
    if a == "--fake-mode" and i + 1 < len(sys.argv): mode = sys.argv[i+1]
if mode == "silent": sys.exit(0)
send({{"type":"ready","protocolVersion":1}})
for line in sys.stdin:
    f = json.loads(line)
    if f.get("type") == "set_host_tools":
        send({{"type":"response","id":f.get("id"),"success":True}})
    elif f.get("type") == "prompt":
        if mode == "hang": time.sleep(30); continue
        if mode == "tool_call":
            send({{"type":"prompt_result","id":f.get("id"),"status":"completed","agentInvoked":True,"sessionSettled":True}})
            break
        send({{"type":"response","id":f.get("id"),"success":True}})
        send({{"type":"host_tool_call","id":"h1","toolCallId":"c1","toolName":"report","arguments":{{"status":"ok"}}}})
        for r in sys.stdin:
            if json.loads(r).get("type") == "host_tool_result":
                send({{"type":"prompt_result","id":f.get("id"),"status":"completed","agentInvoked":True,"sessionSettled":True}})
                break
        break
'''


@pytest.fixture(autouse=True)
def _no_sandbox(monkeypatch):
    monkeypatch.setenv("SISYPHUS_SANDBOX", "0")
    monkeypatch.setenv("SISYPHUS_SANDBOX_REQUIRE", "0")


def _runner(tmp_path, mode=None, rtype="omp", binary=None):
    path = tmp_path / "fake-omp"
    if mode:
        path.write_text(FAKE.format(python=sys.executable))
        path.chmod(0o755)
    return {"name": "probe", "binary": str(binary or path), "type": rtype,
            "model": "", "api_key_env": "", "base_url": "",
            "extra_args": json.dumps(["--fake-mode", mode]) if mode else "[]"}


def test_missing_binary_is_a_binary_failure(tmp_path):
    res = asyncio.run(runner_smoke.smoke_test(
        _runner(tmp_path, binary="definitely-not-installed-xyz"), timeout=5))
    assert res["ok"] is False and res["stage"] == "binary"


def test_unsupported_type_is_named(tmp_path):
    res = asyncio.run(runner_smoke.smoke_test(_runner(tmp_path, rtype="ollama"), timeout=5))
    assert res["ok"] is False and res["stage"] == "binary" and "ollama" in res["detail"]


def test_success_requires_the_host_tool_call(tmp_path):
    res = asyncio.run(runner_smoke.smoke_test(_runner(tmp_path, "normal"), timeout=10))
    assert res["ok"] is True and res["stage"] == "tool_call"


def test_output_without_tool_call_is_its_own_stage(tmp_path):
    res = asyncio.run(runner_smoke.smoke_test(_runner(tmp_path, "tool_call"), timeout=10))
    assert res["ok"] is False and res["stage"] == "tool_call"


def test_silent_exit_is_an_output_failure(tmp_path):
    res = asyncio.run(runner_smoke.smoke_test(_runner(tmp_path, "silent"), timeout=5))
    assert res["ok"] is False and res["stage"] == "output"


def test_a_hang_is_reported_as_hanging(tmp_path):
    res = asyncio.run(runner_smoke.smoke_test(_runner(tmp_path, "hang"), timeout=2))
    assert res["ok"] is False and res["stage"] == "output"
