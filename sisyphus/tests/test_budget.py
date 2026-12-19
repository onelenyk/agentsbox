"""Per-task / daily budget guard (orchestrator._budget_exceeded + handle_event)."""
import pytest

from core import orchestrator, store, usage


def _spend(task_id, cost):
    usage.record_run(task_id, "engineer", "m", {
        "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
        "cache_read": 0, "cache_write": 0, "total_tokens": 0,
        "cost": cost, "steps": 1,
    })


def _caps(task=0, daily=0):
    def get_config(key, default=None):
        return {"task_budget_usd": task, "daily_budget_usd": daily}.get(key, default)
    return get_config


def test_budget_exceeded_over_and_under(db_path, monkeypatch):
    t = store.create_task("g", repo="r")
    _spend(t["id"], 6.0)
    monkeypatch.setattr("core.config.get_config", _caps(task=5.0))
    reason = orchestrator._budget_exceeded(t["id"])
    assert reason and "task budget" in reason

    monkeypatch.setattr("core.config.get_config", _caps(task=10.0))
    assert orchestrator._budget_exceeded(t["id"]) is None


def test_daily_budget(db_path, monkeypatch):
    t = store.create_task("g", repo="r")
    _spend(t["id"], 3.0)
    monkeypatch.setattr("core.config.get_config", _caps(daily=2.0))
    assert "daily budget" in orchestrator._budget_exceeded(t["id"])


def test_token_budget_catches_zero_cost_runs(db_path, monkeypatch):
    t = store.create_task("g", repo="r")
    usage.record_run(t["id"], "engineer", "volum3/fast", {
        "input_tokens": 400, "output_tokens": 150, "reasoning_tokens": 0,
        "cache_read": 0, "cache_write": 0, "total_tokens": 550,
        "cost": 0.0, "steps": 1,
    })
    def caps(key, default=None):
        return {"task_budget_usd": 0, "task_token_budget": 500,
                "daily_budget_usd": 0, "daily_token_budget": 0}.get(key, default)
    monkeypatch.setattr("core.config.get_config", caps)
    assert "token budget" in orchestrator._budget_exceeded(t["id"])


@pytest.mark.asyncio
async def test_worker_run_cap_fails_a_retry_spiral(db_path):
    t = store.create_task("g", repo="r")
    for i in range(orchestrator.DEFAULT_MAX_WORKER_RUNS):
        store.post_message(t["id"], "system", kind="worker_started",
                           text=f"spawning engineer: try {i}")
        store.post_message(t["id"], "system", kind="worker_finished",
                           text="engineer finished")
    d, _ = await orchestrator.handle_event(t["id"], "continue")
    assert d.action == "fail" and "worker run budget" in d.reason
    assert store.get_task(t["id"])["status"] == "failed"


def test_disabled_caps_never_trip(db_path, monkeypatch):
    t = store.create_task("g", repo="r")
    _spend(t["id"], 999.0)
    monkeypatch.setattr("core.config.get_config", _caps(task=0, daily=0))
    assert orchestrator._budget_exceeded(t["id"]) is None


@pytest.mark.asyncio
async def test_handle_event_fails_when_task_budget_hit(db_path, monkeypatch):
    t = store.create_task("g", repo="r")
    _spend(t["id"], 6.0)
    monkeypatch.setattr("core.config.get_config", _caps(task=5.0))
    decision, bg = await orchestrator.handle_event(t["id"], "worker_finished")
    assert decision.action == "fail"
    assert store.get_task(t["id"])["status"] == "failed"


@pytest.mark.asyncio
async def test_daily_budget_pause_resumes_when_budget_clears(db_path, monkeypatch):
    t = store.create_task("g", repo="r")
    _spend(t["id"], 3.0)
    monkeypatch.setattr("core.config.get_config", _caps(daily=2.0))
    await orchestrator.handle_event(t["id"], "worker_finished")
    assert store.get_task(t["id"])["pause_kind"] == "budget"
    monkeypatch.setattr("core.config.get_config", _caps(daily=10.0))
    assert orchestrator.rescue_stalled() >= 1
    assert store.get_task(t["id"])["status"] == "active"


@pytest.mark.asyncio
async def test_human_reply_bypasses_budget(db_path, monkeypatch):
    t = store.create_task("g", repo="r")
    _spend(t["id"], 6.0)
    monkeypatch.setattr("core.config.get_config", _caps(task=5.0))

    async def decide(task, thread):
        return orchestrator.Decision(action="note", why="proceeding")

    decision, bg = await orchestrator.handle_event(t["id"], "human_replied", decide_fn=decide)
    assert decision.why != "budget guard"


def test_daily_cap_defaults_on_when_unset(db_path, monkeypatch):
    t = store.create_task("g", repo="r")
    _spend(t["id"], 11.0)
    # a config with NO daily_budget_usd key at all: get_config returns the default
    monkeypatch.setattr("core.config.get_config",
                        lambda k, d=None: {"task_budget_usd": 0}.get(k, d))
    reason = orchestrator._budget_exceeded(t["id"])
    assert reason and "daily budget" in reason and "$10.00 cap" in reason


def test_explicit_zero_still_means_off(db_path, monkeypatch):
    t = store.create_task("g", repo="r")
    _spend(t["id"], 999.0)
    monkeypatch.setattr("core.config.get_config", _caps(task=0, daily=0))
    assert orchestrator._budget_exceeded(t["id"]) is None
