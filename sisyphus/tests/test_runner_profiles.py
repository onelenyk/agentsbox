"""Runner profile — Sisyphus drives omp over RPC only."""
import pytest

from core import runner_profiles as rp


def test_omp_is_the_supported_runner():
    assert rp.SUPPORTED_TYPES == ("omp",)
    assert rp.normalize_type({"type": ""}) == "omp"
    assert rp.normalize_type({"type": "omp"}) == "omp"
    with pytest.raises(rp.UnsupportedRunner):
        rp.normalize_type({"type": "opencode"})


def test_run_timeouts_resolve_from_row_over_type_default():
    assert rp.effective_timeouts({"type": "omp"}) == rp.TIMEOUT_DEFAULTS["omp"]
    assert rp.effective_timeouts({"type": "omp", "idle_timeout": 30, "timeout": 90}) == (30, 90)
    assert rp.effective_timeouts({"type": "omp", "idle_timeout": "bad"})[0] == rp.TIMEOUT_DEFAULTS["omp"][0]


def test_version_is_only_noted_when_it_drifts():
    assert rp.parse_version("omp/19.8.4") == "19.8.4"
    assert rp.version_note("omp", "19.8.4") is None
    assert "verified against 19.8.4" in rp.version_note("omp", "20.0.0")
    assert rp.version_note("omp", "") is None


def test_omp_owns_no_worktree_artifacts_and_plain_tool_names():
    assert rp.workspace_artifacts("omp") == []
    assert rp.workspace_artifact_labels() == []
    assert rp.tool_prefix("omp", "sisyphus_agent") == ""
    assert rp.worker_home("omp", "/workspace") is None
    assert rp.env_to_drop("omp", {"auth_mode": "login"}) == ()


def test_api_key_env_overlay_only_when_configured(monkeypatch):
    monkeypatch.setattr("core.credentials.get", lambda name: "secret")
    assert rp.build_env("omp", {"auth_mode": "login", "api_key_env": "X"}) == {}
    assert rp.build_env("omp", {"auth_mode": "env", "api_key_env": "X"}) == {"X": "secret"}
