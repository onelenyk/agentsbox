"""Runner profile — Sisyphus drives one runtime: `omp --mode rpc`."""
import re

SUPPORTED_TYPES = ("omp",)
DEFAULT_TYPE = "omp"


class UnsupportedRunner(ValueError):
    """Raised for a runner row whose type has no launch profile."""


def normalize_type(runner: dict) -> str:
    rtype = ((runner or {}).get("type") or "").strip() or DEFAULT_TYPE
    if rtype not in SUPPORTED_TYPES:
        raise UnsupportedRunner(
            f"runner type {rtype!r} has no launch profile; supported: {', '.join(SUPPORTED_TYPES)}"
        )
    return rtype


def suggested_config(rtype: str) -> dict:
    return {"api_key_env": "", "base_url": "", "model": "",
            "hint": "Uses your existing omp login (`omp` → /login); blank model uses omp's default."}


def credential_store(rtype: str):
    return "your omp login (~/.omp/agent — `omp` then /login)"


TIMEOUT_DEFAULTS = {"omp": (600, 1800)}
FALLBACK_TIMEOUTS = (300, 1800)


def _positive_timeout(value):
    if value is None or value == "":
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def effective_timeouts(runner: dict) -> tuple:
    """(idle, total) seconds a run of *runner* lives under."""
    idle_default, total_default = TIMEOUT_DEFAULTS.get(
        ((runner or {}).get("type") or "").strip() or DEFAULT_TYPE, FALLBACK_TIMEOUTS)
    idle = _positive_timeout((runner or {}).get("idle_timeout"))
    total = _positive_timeout((runner or {}).get("timeout"))
    return (idle or idle_default, total or total_default)


VERIFIED_VERSIONS = {"omp": "19.8.4"}


def parse_version(out: str) -> str:
    m = re.search(r"\d+\.\d+(?:\.\d+)?", out or "")
    return m.group(0) if m else ""


def version_note(rtype: str, version: str):
    verified = VERIFIED_VERSIONS.get(rtype)
    if not verified or not version or version == verified:
        return None
    return (f"{rtype} {version} is installed; this daemon's RPC flags were "
            f"verified against {verified}")


def workspace_artifacts(rtype=None) -> list:
    """Components a runner owns inside a working tree — omp owns none."""
    return []


def workspace_artifact_labels() -> list:
    return []


def tool_prefix(rtype: str, server_name: str) -> str:
    """Host tools keep their plain names in omp."""
    return ""


def worker_home(rtype: str, root: str):
    """None keeps the real HOME so omp finds its own login."""
    return None


def env_to_drop(rtype: str, runner: dict) -> tuple:
    return ()


def build_env(rtype: str, runner: dict) -> dict:
    """Optional provider key overlay for an omp runner row."""
    from .runners import auth_mode

    overlay: dict = {}
    mode = auth_mode(runner)
    api_env = (runner.get("api_key_env") or "").strip()
    if mode == "login" or not api_env:
        return overlay
    if mode == "key":
        from . import keychain
        pasted = keychain.read(runner.get("id") or "") or ""
        if pasted:
            overlay[api_env] = pasted
        return overlay
    from .credentials import get as _credential
    key = _credential(api_env)
    if key:
        overlay[api_env] = key
    return overlay
