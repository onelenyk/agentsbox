"""Subscription limits and model classes — which runner a spawn gets.

The failure this guards: a runner pinned to an agent kept being used after its
subscription ran dry, and switching meant a human editing the runner by hand.
Now an agent's class lists runner+model options in order, and a spawn takes
the first one whose provider still has room.
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from core import agents, limits, model_classes, orchestrator, store, usage
from core.runners import add_runner


def _iso(delta_minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=delta_minutes)).isoformat()


@pytest.fixture
def two_runners(db_path):
    claude = add_runner("claude", "/bin/true", runner_type="omp", model="claude/haiku")
    oc = add_runner("oc", "/bin/true", runner_type="omp",
                    model="opencode-go/deepseek-v4-flash")
    return claude, oc


class TestProviderOf:
    def test_claude_on_its_login_spends_the_subscription(self, db_path):
        assert limits.provider_of({"type": "claude-cli"}) == "claude"

    def test_claude_on_a_key_is_billed_per_token(self, db_path):
        assert limits.provider_of({"type": "claude-cli", "auth_mode": "key"}) == "anthropic"

    def test_opencode_names_it_in_the_model_prefix(self, db_path):
        r = {"type": "opencode", "model": "openrouter/x"}
        assert limits.provider_of(r) == "openrouter"
        assert limits.provider_of(r, "opencode-go/deepseek-v4-flash") == "opencode-go"


class TestClaudeWindowsFromTheRun:
    def _event(self, status="allowed", five=0.03, week=0.48, hit="five_hour"):
        reset = int((datetime.now(timezone.utc) + timedelta(hours=2)).timestamp())
        return json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": status, "rateLimitType": hit, "resetsAt": reset,
            "unifiedWindows": {"five_hour": {"utilization": five, "resetsAt": reset},
                               "seven_day": {"utilization": week, "resetsAt": reset}}}})

    def test_utilisation_is_a_fraction(self, db_path):
        assert limits.observe_run("claude", "noise\n" + self._event() + "\n")
        spans = {w["span"]: w for w in limits.windows("claude")}
        assert round(spans["week"]["percent"]) == 48
        assert round(spans["5h"]["percent"]) == 3
        assert limits.blocked_until("claude") is None

    def test_a_rejected_run_marks_its_window_full(self, db_path):
        limits.observe_run("claude", self._event(status="rejected", five=0.4))
        spans = {w["span"]: w for w in limits.windows("claude")}
        assert spans["5h"]["status"] == "rejected" and spans["5h"]["percent"] == 100
        assert limits.blocked_until("claude") is not None

    def test_other_providers_are_not_read_as_claude(self, db_path):
        assert not limits.observe_run("opencode-go", self._event())
        assert limits.windows("claude") == []


class TestBlockedUntil:
    def test_a_full_window_blocks_until_it_resets(self, db_path):
        limits.record("opencode-go", "month", 99, _iso(60))
        assert limits.blocked_until("opencode-go") is not None

    def test_a_full_window_whose_reset_has_passed_is_stale(self, db_path):
        limits.record("opencode-go", "month", 99, _iso(-5))
        assert limits.blocked_until("opencode-go") is None

    def test_below_the_threshold_is_usable(self, db_path):
        limits.record("opencode-go", "week", 80, _iso(60))
        assert limits.blocked_until("opencode-go") is None

    def test_a_key_billed_provider_is_never_blocked(self, db_path):
        limits.record("openrouter", "month", 100, _iso(60))
        assert limits.blocked_until("openrouter") is None


class TestChoose:
    def test_an_empty_class_uses_the_default_runner(self, two_runners):
        c = model_classes.choose("engineer")
        assert c.source == "default" and c.runner is not None

    def test_default_and_pinned_runner_obey_cooldown(self, two_runners):
        from core.runners import get_default_runner
        default = get_default_runner()
        provider = limits.provider_of(default)
        limits.cooldown(provider, "401")
        c = model_classes.choose("engineer")
        assert c.runner is None and c.source == "default"
        assert "set aside" in c.skipped[0][1]
        limits.record(provider, "cooldown", 100, _iso(-1), "rejected")
        assert model_classes.choose("engineer").runner_name == default["name"]

    def test_the_first_option_with_room_wins(self, two_runners):
        claude, oc = two_runners
        model_classes.set_options("worker", [
            {"runner_id": oc["id"], "model": "opencode-go/deepseek-v4-flash"},
            {"runner_id": claude["id"], "model": "claude-haiku-4-5"}])
        c = model_classes.choose("engineer")
        assert (c.runner_name, c.model, c.provider) == ("oc", "opencode-go/deepseek-v4-flash", "opencode-go")

        limits.record("opencode-go", "5h", 100, _iso(30), "rejected")
        c = model_classes.choose("engineer")
        assert (c.runner_name, c.model) == ("claude", "claude-haiku-4-5")
        assert "opencode-go limit" in c.skipped[0][1]

    def test_every_option_spent_gives_no_runner_and_when(self, two_runners):
        claude, oc = two_runners
        model_classes.set_options("worker", [
            {"runner_id": oc["id"], "model": "opencode-go/deepseek-v4-flash"},
            {"runner_id": claude["id"], "model": ""}])
        limits.record("opencode-go", "5h", 100, _iso(30), "rejected")
        limits.record("claude", "week", 97, _iso(90))
        c = model_classes.choose("engineer")
        assert c.runner is None and c.source == "class"
        assert c.until is not None
        assert "no runner in class 'worker'" in c.why_none("worker")

    def test_the_orchestrator_reads_its_own_class(self, two_runners):
        claude, oc = two_runners
        model_classes.set_options("orchestrator", [{"runner_id": claude["id"], "model": "claude-fable-5-1"}])
        model_classes.set_options("worker", [{"runner_id": oc["id"], "model": ""}])
        assert model_classes.choose("orchestrator").model == "claude-fable-5-1"
        assert model_classes.choose("engineer").runner_name == "oc"

    def test_an_agent_can_name_the_other_class(self, two_runners):
        claude, oc = two_runners
        model_classes.set_options("orchestrator", [{"runner_id": claude["id"], "model": "claude-fable-5-1"}])
        agents.update_agent("engineer", model_class="orchestrator")
        assert model_classes.choose("engineer").model == "claude-fable-5-1"

    def test_a_pin_wins_over_the_class(self, two_runners):
        claude, oc = two_runners
        model_classes.set_options("worker", [{"runner_id": oc["id"], "model": ""}])
        agents.update_agent("engineer", runner_id=claude["id"], model="claude-haiku-4-5")
        c = model_classes.choose("engineer")
        assert (c.source, c.runner_name) == ("pin", "claude")


class TestParking:
    def _exhaust(self, two_runners):
        claude, oc = two_runners
        model_classes.set_options("worker", [{"runner_id": oc["id"], "model": "opencode-go/x"}])
        limits.record("opencode-go", "5h", 100, _iso(30), "rejected")

    def test_a_spawn_with_no_runner_parks_instead_of_running(self, two_runners, monkeypatch):
        self._exhaust(two_runners)
        spawned = []

        async def fake_spawn(*a, **kw):
            spawned.append(a)
        monkeypatch.setattr(orchestrator, "spawn_worker", fake_spawn)
        t = store.create_task("g", repo="r")
        asyncio.run(orchestrator._spawn_worker_safe(t["id"], "engineer", "x", None))

        assert spawned == []
        task = store.get_task(t["id"])
        assert (task["status"], task["pause_kind"]) == ("paused", "limits")
        kinds = [m["kind"] for m in store.get_thread(t["id"])]
        # No queued marker and no worker_finished: nothing ran, and a pinned
        # task's attempts are not spent on a run that never happened.
        assert "worker_queued" not in kinds and "worker_finished" not in kinds
        assert any("[limits]" in m["text"] and "resumes on its own" in m["text"]
                   for m in store.get_thread(t["id"]))

    def test_a_freed_window_resumes_the_task(self, two_runners, monkeypatch):
        self._exhaust(two_runners)
        emitted = []
        monkeypatch.setattr(orchestrator, "emit", lambda tid, ev: emitted.append((tid, ev)))
        t = store.create_task("g", repo="r")
        orchestrator._park_for_limits(t["id"], "engineer", "spent")

        assert limits.resume_ready() == 0          # still spent
        limits.record("opencode-go", "5h", 10, _iso(300))
        assert limits.resume_ready() == 1
        assert store.get_task(t["id"])["status"] == "active"
        assert emitted == [(t["id"], "continue")]
        assert limits.resume_ready() == 0          # parked once, resumed once

    def test_a_task_someone_moved_on_is_just_forgotten(self, two_runners, monkeypatch):
        self._exhaust(two_runners)
        monkeypatch.setattr(orchestrator, "emit", lambda *a: None)
        t = store.create_task("g", repo="r")
        orchestrator._park_for_limits(t["id"], "engineer", "spent")
        store.set_status(t["id"], "failed")
        assert limits.resume_ready() == 0
        assert store.get_task(t["id"])["status"] == "failed"


class TestBudgetsCountRealMoney:
    def _run(self, task_id, cost, provider):
        usage.record_run(task_id, "engineer", "m", {
            "input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0,
            "cache_read": 0, "cache_write": 0, "total_tokens": 0,
            "cost": cost, "steps": 1}, provider=provider)

    def test_subscription_runs_are_left_out(self, db_path):
        t = store.create_task("g", repo="r")
        self._run(t["id"], 4.0, "claude")
        self._run(t["id"], 3.0, "opencode-go")
        self._run(t["id"], 0.5, "openrouter")
        self._run(t["id"], 0.25, "")              # a row from before the column
        assert usage.task_cost(t["id"]) == pytest.approx(0.75)
        assert usage.today_cost() == pytest.approx(0.75)


class TestRunnersPage:
    def test_the_plan_renders_and_edits(self, two_runners):
        from fastapi.testclient import TestClient
        from web.app import app
        claude, oc = two_runners
        limits.record("opencode-go", "week", 42, _iso(600))
        client = TestClient(app)

        r = client.post("/api/classes/worker/add", data={"runner_id": oc["id"], "model": "opencode-go/x"})
        assert r.status_code == 200 and "opencode-go/x" in r.text
        client.post("/api/classes/worker/add", data={"runner_id": claude["id"], "model": "claude-haiku-4-5"})
        client.post("/api/classes/worker/1/up")
        assert [o["runner_id"] for o in model_classes.get_class("worker")["options"]] == [claude["id"], oc["id"]]
        r = client.post("/api/classes/worker/0/remove")
        assert [o["runner_id"] for o in model_classes.get_class("worker")["options"]] == [oc["id"]]

        page = client.get("/api/runners/plan").text
        assert "OpenCode Go" in page and "42%" in page
        assert "Worker class" in page and "in use" in page

    def test_each_opencode_provider_is_its_own_account(self, two_runners, monkeypatch):
        """opencode holds keys for several providers at once; each is an account
        an option can be drawn from, with its own models and limit state."""
        from fastapi.testclient import TestClient
        from core import runner_catalog
        from web.app import app
        claude, oc = two_runners
        groups = {
            "omp": [
                {"id": "deepseek", "label": "DeepSeek", "models": [
                    {"id": "deepseek/deepseek-flash", "name": "DeepSeek Flash", "ctx": "1M", "price": "$0.1 / $0.2"}]},
                {"id": "opencode-go", "label": "OpenCode Go", "models": [
                    {"id": "opencode-go/deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash", "ctx": "", "price": ""}]},
            ],
        }
        monkeypatch.setattr(runner_catalog, "models", lambda rtype, binary: groups.get(rtype, []))
        monkeypatch.setattr(runner_catalog, "login_status", lambda rtype, binary: (
            {"ok": True, "providers": ["deepseek", "opencode-go"]} if rtype == "omp" else {"ok": True}))
        limits.record("opencode-go", "week", 100, _iso(600), "rejected")
        model_classes.add("worker", oc["id"], "deepseek/deepseek-flash")

        found = {a["provider"]: a for a in model_classes.accounts() if a["runner_id"] == oc["id"]}
        assert found["deepseek"]["used_by"] == ["worker #1"]
        assert found["deepseek"]["n_models"] == 1 and found["deepseek"]["state"] == "ready"
        assert found["opencode-go"]["state"] == "limit"
        assert found["deepseek"]["key"] == model_classes.account_key(oc["id"], "deepseek")

        client = TestClient(app)
        picker = client.get("/api/classes/models",
                            params={"account": found["opencode-go"]["key"]}).text
        assert "opencode-go/deepseek-v4.1-flash" in picker and "deepseek/deepseek-flash" not in picker

        client.post("/api/classes/worker/add", data={
            "account": found["opencode-go"]["key"], "model": "opencode-go/deepseek-v4.1-flash"})
        assert model_classes.get_class("worker")["options"][-1] == {
            "runner_id": oc["id"], "model": "opencode-go/deepseek-v4.1-flash"}
        page = client.get("/api/runners/plan").text
        assert "Accounts" in page and "DeepSeek" in page and "worker #2" in page

    def test_a_failed_poll_is_shown_and_old_windows_read_as_over(self, two_runners, monkeypatch):
        """A poll that fails used to leave weeks-old numbers looking current."""
        from fastapi.testclient import TestClient
        from web.app import app
        _, oc = two_runners
        model_classes.add("worker", oc["id"], "opencode-go/deepseek-v4.1-flash")
        limits.record("opencode-go", "week", 23, _iso(-3600))
        monkeypatch.setattr(limits, "_poll_opencode_go",
                            lambda: "usage request failed: HTTP 401 api_key_expired")
        limits.poll_opencode_go()
        go = next(s for s in limits.view() if s["provider"] == "opencode-go")
        assert "api_key_expired" in go["poll_error"]
        assert [w["stale"] for w in go["windows"]] == [True]
        page = TestClient(app).get("/api/runners/plan").text
        assert "Can't read the limits now" in page and "window over" in page

        monkeypatch.setattr(limits, "_poll_opencode_go", lambda: None)
        limits.poll_opencode_go()
        assert not next(s for s in limits.view() if s["provider"] == "opencode-go")["poll_error"]

    def test_accounts_no_class_spends_are_folded_away(self, two_runners, monkeypatch):
        from fastapi.testclient import TestClient
        from core import runner_catalog
        from web.app import app
        _, oc = two_runners
        groups = [{"id": p, "label": p.title(), "models": [
                      {"id": f"{p}/m1", "name": "M1", "ctx": "", "price": ""},
                      {"id": f"{p}/m2", "name": "M2", "ctx": "", "price": ""}]}
                  for p in ("opencode-go", "deepseek", "openrouter")]
        monkeypatch.setattr(runner_catalog, "models",
                            lambda rtype, binary: groups if rtype == "omp" else [])
        monkeypatch.setattr(runner_catalog, "login_status", lambda rtype, binary: {"ok": True})
        model_classes.add("worker", oc["id"], "opencode-go/m2")

        page = TestClient(app).get("/api/runners/plan").text
        assert "more signed in, not used by any class" in page
        # The add form opens on the model the class already uses.
        assert '<option value="opencode-go/m2" selected>' in page

    def test_a_disabled_runner_says_so_and_can_be_turned_back_on(self, two_runners):
        from fastapi.testclient import TestClient
        from core.runners import get_runner, update_runner
        from web.app import app
        claude, _ = two_runners
        update_runner(claude["id"], enabled=0)
        client = TestClient(app)
        cards = client.get("/api/runners/list").text
        assert "disabled — no agent runs on it" in cards and "Enable" in cards
        r = client.post(f"/api/runners/{claude['id']}/enable", data={"on": 1})
        assert r.status_code == 200 and r.headers["HX-Trigger"] == "runnersUpdated"
        assert get_runner(claude["id"])["enabled"] == 1

    def test_unpinning_an_agent_from_the_edit_form_clears_the_pin(self, two_runners):
        from fastapi.testclient import TestClient
        from web.app import app
        claude, _ = two_runners
        agents.update_agent("engineer", runner_id=claude["id"])
        TestClient(app).post("/api/agents/engineer/edit",
                             data={"persona": "p", "runner_id": "", "model": "", "model_class": ""})
        assert not agents.get_agent("engineer")["runner_id"]


class TestProviderFaults:
    def _result(self, **kw):
        from core.launcher import AgentResult
        return AgentResult(**{"status": "completed", **kw})

    def test_what_counts_against_the_provider(self, db_path):
        one = {"steps": 1}
        assert limits.provider_fault(self._result(raw_stdout="402")) is not None
        assert limits.provider_fault(self._result(status="timeout", error="idle")) is not None
        assert limits.provider_fault(self._result(usage=one)) is None          # it reached the model
        assert limits.provider_fault(self._result(status="timeout", usage=one)) is None
        assert limits.provider_fault(self._result(status="cancelled")) is None

    def test_a_set_aside_provider_is_skipped_until_it_cools_down(self, two_runners):
        claude, oc = two_runners
        model_classes.set_options("worker", [
            {"runner_id": oc["id"], "model": "openrouter/some-model"},
            {"runner_id": claude["id"], "model": "claude-haiku-4-5"}])
        assert model_classes.choose("engineer").runner_name == "oc"
        # A key-billed provider has no windows, but a fault still sets it aside.
        assert limits.cooldown("openrouter", "402") is not None
        c = model_classes.choose("engineer")
        assert c.runner_name == "claude"
        assert "set aside" in c.skipped[0][1]
        assert "openrouter" in limits.providers_in_use()

        limits.record("openrouter", "cooldown", 100, _iso(-1), "rejected")   # cooled down
        assert model_classes.choose("engineer").runner_name == "oc"
        assert all(w["span"] != "cooldown" for p in limits.view() for w in p["windows"])

    def test_daemon_shutdown_skips_cooldown_on_zero_step_failure(self, db_path):
        from core import lifecycle, worker
        try:
            lifecycle._STOPPING = True
            assert limits.provider_fault(self._result(raw_stdout="402")) is not None
            assert limits.cooldown("test-provider", "402") is not None
            initial_cooldown = limits.cooldown_until("test-provider")
            assert initial_cooldown is not None

            limits.record("test-provider", "cooldown", 0, None)
            assert limits.cooldown_until("test-provider") is None
            note = worker._set_aside_note("test-provider", self._result(raw_stdout="402"))
            assert note == ""
            assert limits.cooldown_until("test-provider") is None
        finally:
            lifecycle._STOPPING = False


class TestPollingOpenCodeGo:
    """The real request path: what the provider answers becomes a window, or an
    error that says what to do."""

    class _Resp:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return self.body

    def test_no_key_says_sign_in(self, db_path, monkeypatch):
        monkeypatch.setattr(limits, "_opencode_go_key", lambda: "")
        assert "not signed in" in limits.poll_opencode_go()
        assert "opencode-go" in limits._last_poll_error
        limits._last_poll_error.clear()

    def test_an_http_error_carries_the_providers_own_reason(self, db_path, monkeypatch):
        import io
        import urllib.error
        monkeypatch.setattr(limits, "_opencode_go_key", lambda: "k")

        def refuse(req, timeout=15):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {},
                                         io.BytesIO(b'{"error": {"code": "api_key_expired"}}'))
        monkeypatch.setattr(limits.urllib.request, "urlopen", refuse)
        assert limits.poll_opencode_go() == "usage request failed: HTTP 401 api_key_expired"
        limits._last_poll_error.clear()

    def test_an_unreadable_error_body_is_just_the_status(self, db_path, monkeypatch):
        import io
        import urllib.error
        exc = urllib.error.HTTPError("u", 500, "no", {}, io.BytesIO(b"<html>"))
        assert limits._api_error(exc) == ""

    def test_a_good_answer_records_its_windows(self, db_path, monkeypatch):
        monkeypatch.setattr(limits, "_opencode_go_key", lambda: "k")
        body = {"usage": {"rolling": {"percent": 12, "resetsAt": _iso(60)},
                          "weekly": {"percent": 100, "status": "limited", "resetsAt": _iso(600)},
                          "monthly": "not a window"}}
        monkeypatch.setattr(limits.urllib.request, "urlopen",
                            lambda req, timeout=15: self._Resp(json.dumps(body).encode()))
        assert limits.poll_opencode_go() is None
        got = {w["span"]: w for w in limits.windows("opencode-go")}
        assert set(got) == {"5h", "week"}
        assert got["5h"]["percent"] == 12 and got["week"]["status"] == "rejected"

    def test_the_key_comes_from_opencodes_own_auth_file(self, tmp_path, monkeypatch):
        from core import runner_catalog
        auth = tmp_path / "auth.json"
        monkeypatch.setattr(runner_catalog, "OPENCODE_AUTH_PATH", auth)
        assert limits._opencode_go_key() == ""            # no file
        auth.write_text('{"opencode-go": {"key": "sk-1"}}')
        assert limits._opencode_go_key() == "sk-1"
        auth.write_text('{"opencode-go": "garbled"}')
        assert limits._opencode_go_key() == ""
