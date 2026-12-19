"""Autopilot — named autonomous automations that fire on a schedule (cron or
interval) or an event, create a task, and let the normal orchestrator loop run
it. Turns Sisyphus from reactive into proactive.

Firing = store.create_task(...) + orchestrator.emit(task_id, "created"): an
autopilot task is an ordinary task and inherits every guardrail (worker
semaphore, per-task budget, pass budget). The tick loop lives on the daemon's
event loop next to orchestrator.dispatch_forever.
"""
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from uuid import uuid4

from core.db import get_conn

logger = logging.getLogger(__name__)

_TERMINAL = ("done", "failed")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dict(row) -> Optional[dict]:
    return dict(row) if row is not None else None


def init_autopilot_table() -> None:
    conn = get_conn()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS autopilots (
            id               TEXT PRIMARY KEY,
            name             TEXT NOT NULL,
            description      TEXT NOT NULL DEFAULT '',
            trigger_type     TEXT NOT NULL DEFAULT 'schedule',
            cron             TEXT NOT NULL DEFAULT '',
            interval_seconds INTEGER NOT NULL DEFAULT 0,
            webhook_platform TEXT NOT NULL DEFAULT '',
            webhook_event    TEXT NOT NULL DEFAULT '',
            goal_template    TEXT NOT NULL DEFAULT '',
            repo             TEXT NOT NULL DEFAULT '',
            agent            TEXT NOT NULL DEFAULT '',
            enabled          INTEGER NOT NULL DEFAULT 1,
            skip_if_running  INTEGER NOT NULL DEFAULT 1,
            last_run         TEXT,
            next_run         TEXT,
            last_task_id     TEXT,
            run_count        INTEGER NOT NULL DEFAULT 0,
            created_at       TEXT NOT NULL,
            updated_at       TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()


# ── schedule math ───────────────────────────────────────────────────────

def _cron_trigger(cron: str):
    """(trigger, "") for a crontab string this scheduler can actually fire, or
    (None, reason).

    The single place a cron is parsed, so what the UI calls broken is exactly
    what the tick cannot fire. Two parsers would eventually disagree, and the
    one that disagreed quietly would be this one.
    """
    try:
        from apscheduler.triggers.cron import CronTrigger
        return CronTrigger.from_crontab(cron.strip(), timezone=timezone.utc), ""
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)


def compute_next_run(ap: dict, after: Optional[datetime] = None) -> Optional[str]:
    """Next fire time (ISO UTC) for a schedule autopilot, or None if not a
    schedule / not computable. Cron via apscheduler; interval via now+seconds."""
    now = after or datetime.now(timezone.utc)
    if (ap.get("cron") or "").strip():
        trig, err = _cron_trigger(ap["cron"])
        if trig is None:
            logger.warning("autopilot %s: bad cron %r (%s)", ap.get("id"), ap.get("cron"), err)
            return None
        try:
            nxt = trig.get_next_fire_time(None, now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("autopilot %s: cron %r yields no next fire time (%s)",
                           ap.get("id"), ap.get("cron"), exc)
            return None
        return nxt.isoformat() if nxt else None
    secs = int(ap.get("interval_seconds") or 0)
    if secs > 0:
        return (now + timedelta(seconds=secs)).isoformat()
    return None


def schedule_problem(ap: dict) -> Optional[str]:
    """Why this automation's clock can never fire it, or None if it can.

    A schedule autopilot whose cron the scheduler cannot parse is stored with
    next_run NULL, and the list rendered NULL as the same "-" that a webhook
    autopilot and a paused one show. Three states behind one dash: two of them
    healthy, one that will never run again and says so nowhere once the
    create-time warning has scrolled out of the daemon log. tick_once cannot
    re-warn either -- it only considers rows whose next_run is set, so the
    broken one is passed over in silence every tick, forever.

    Only the clock is judged. A webhook autopilot fires on a callback and is
    supposed to carry no next_run, and `enabled` is the operator's own choice:
    a paused automation is not a broken one.
    """
    if (ap.get("trigger_type") or "") != "schedule":
        return None
    cron = (ap.get("cron") or "").strip()
    if cron:
        trig, err = _cron_trigger(cron)
        if trig is not None:
            return None
        return f"cron {cron!r} is not valid ({err}) — this automation can never fire"
    if int(ap.get("interval_seconds") or 0) > 0:
        return None
    return "a schedule with neither a cron nor an interval — this automation can never fire"


_WEEKDAYS = {"0": "Sun", "1": "Mon", "2": "Tue", "3": "Wed", "4": "Thu",
             "5": "Fri", "6": "Sat", "7": "Sun",
             "sun": "Sun", "mon": "Mon", "tue": "Tue", "wed": "Wed",
             "thu": "Thu", "fri": "Fri", "sat": "Sat"}


def describe_schedule(ap: dict) -> str:
    """When this automation fires, in the words a person would use.

    `0 3 * * *` is a fact about cron, not an answer to "when does this run" —
    and it is the answer a board has room for. Anything this cannot phrase
    falls back to the cron itself rather than guessing.
    """
    kind = (ap.get("trigger_type") or "").strip()
    if kind == "webhook":
        where = (ap.get("webhook_platform") or "").strip()
        event = (ap.get("webhook_event") or "").strip()
        return " · ".join(p for p in ("webhook", where, event) if p)

    every = int(ap.get("interval_seconds") or 0)
    if every > 0 and not (ap.get("cron") or "").strip():
        if every % 3600 == 0:
            return f"every {every // 3600}h"
        if every % 60 == 0:
            return f"every {every // 60}m"
        return f"every {every}s"

    cron = (ap.get("cron") or "").strip()
    parts = cron.split()
    if len(parts) != 5:
        return cron or "no schedule"
    minute, hour, dom, mon, dow = parts
    if minute.isdigit() and hour.isdigit():
        # The scheduler reads cron in UTC; a person reads a clock in their own
        # zone. "daily 06:07" for a run that lands at 09:07 was simply wrong.
        hour, minute, dow = _to_local(int(hour), int(minute), dow)
    if minute.startswith("*/") and hour == "*" and (dom, mon, dow) == ("*", "*", "*"):
        return f"every {minute[2:]}m"
    if hour.startswith("*/") and minute.isdigit() and (dom, mon, dow) == ("*", "*", "*"):
        return f"every {hour[2:]}h at :{int(minute):02d}"
    if minute.isdigit() and hour == "*" and (dom, mon, dow) == ("*", "*", "*"):
        return f"hourly at :{int(minute):02d}"
    if minute.isdigit() and hour.isdigit():
        at = f"{int(hour):02d}:{int(minute):02d}"
        if (dom, mon, dow) == ("*", "*", "*"):
            return f"daily {at}"
        if dom == "*" and mon == "*" and dow.lower() in _WEEKDAYS:
            return f"{_WEEKDAYS[dow.lower()]} {at}"
        if dom.isdigit() and mon == "*" and dow == "*":
            return f"monthly on the {int(dom)}{'st' if dom == '1' else ('nd' if dom == '2' else ('rd' if dom == '3' else 'th'))} at {at}"
    return cron


def _to_local(hour: int, minute: int, dow: str):
    """A UTC hh:mm (and cron weekday) as the local clock shows it. A weekday
    moves with the time when the shift crosses midnight."""
    utc = datetime.now(timezone.utc).replace(hour=hour, minute=minute, second=0, microsecond=0)
    local = utc.astimezone()
    shift = (local.date() - utc.date()).days
    if shift and dow.isdigit():
        dow = str((int(dow) + shift) % 7)
    return str(local.hour), str(local.minute), dow


_DAY_NAMES = {"Sun": "Sunday", "Mon": "Monday", "Tue": "Tuesday", "Wed": "Wednesday",
              "Thu": "Thursday", "Fri": "Friday", "Sat": "Saturday"}

# Events a person would recognise, phrased as "when …". Anything else is read
# off the event name.
_EVENT_WORDS = {
    ("jira", "issue_created"): "a Jira issue is created",
    ("jira", "issue_updated"): "a Jira issue is updated",
    ("github", "push"): "someone pushes to GitHub",
    ("github", "pull_request"): "a GitHub pull request opens or changes",
    ("github", "issues"): "a GitHub issue opens or changes",
    ("gitlab", "merge_request"): "a GitLab merge request opens or changes",
    ("gitlab", "push"): "someone pushes to GitLab",
}


def _clock(when: Optional[str], now: datetime) -> Optional[dict]:
    """An instant as a person reads it: 'today 09:07', and how far away."""
    if not when:
        return None
    try:
        t = datetime.fromisoformat(when)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    local, today = t.astimezone(), now.astimezone().date()
    days = (local.date() - today).days
    day = {0: "today", 1: "tomorrow", -1: "yesterday"}.get(days, local.strftime("%a %-d %b"))
    secs = int((t - now).total_seconds())
    ago = abs(secs)
    span = (f"{ago // 86400}d" if ago >= 86400 else
            f"{ago // 3600}h {ago % 3600 // 60:02d}m" if ago >= 3600 else f"{max(ago // 60, 1)}m")
    return {"day": day, "time": local.strftime("%H:%M"),
            "rel": f"in {span}" if secs >= 0 else f"{span} ago"}


def explain(ap: dict, now: Optional[datetime] = None) -> dict:
    """Everything the autopilot page says about when an automation runs, in
    sentences: what sets it off, the raw setting behind that, and its next and
    last run on the reader's own clock."""
    now = now or datetime.now(timezone.utc)
    kind = (ap.get("trigger_type") or "").strip()
    out = {"icon": "⏰", "sentence": "", "detail": "", "next": None, "never": "",
           "last": _clock(ap.get("last_run"), now)}
    if kind == "webhook":
        platform = (ap.get("webhook_platform") or "").strip().lower()
        event = (ap.get("webhook_event") or "").strip()
        words = _EVENT_WORDS.get((platform, event)) or (
            f"{platform.capitalize() or 'a service'} reports “{event.replace('_', ' ')}”" if event
            else f"{platform.capitalize() or 'a service'} sends any event")
        out.update(icon="🔔", sentence=f"When {words}",
                   detail=f"listens at POST /api/v1/webhooks/{platform or '…'}"
                          + (f" for “{event}”" if event else ""),
                   never="runs only when the event arrives")
        return out
    if kind != "schedule" or not is_schedule(ap):
        out.update(icon="▶", sentence="Only when you press Run now", never="no schedule")
        return out
    short = describe_schedule(ap)
    cron = (ap.get("cron") or "").strip()
    sentence = short
    m = re.match(r"^daily (\d\d:\d\d)$", short)
    if m:
        sentence = f"Every day at {m.group(1)}"
    elif re.match(r"^(Sun|Mon|Tue|Wed|Thu|Fri|Sat) \d\d:\d\d$", short):
        day, at = short.split()
        sentence = f"Every {_DAY_NAMES[day]} at {at}"
    elif short.startswith(("every ", "hourly", "monthly")):
        sentence = short[0].upper() + short[1:]
    elif short == cron:
        sentence = "On a custom schedule"
    tz = datetime.now().astimezone().strftime("%Z") or "local"
    out["sentence"] = sentence + (f" ({tz})" if re.search(r"\d\d:\d\d", sentence) else "")
    if cron:
        out["detail"] = f"cron “{cron}”, read in UTC"
    else:
        out["detail"] = f"every {int(ap.get('interval_seconds') or 0)} seconds"
    problem = schedule_problem(ap)
    if problem:
        out["never"] = problem
    elif not ap.get("enabled"):
        out["never"] = "paused"
    else:
        out["next"] = _clock(ap.get("next_run"), now)
    return out


def is_schedule(ap: dict) -> bool:
    return ap.get("trigger_type") == "schedule" and (
        bool((ap.get("cron") or "").strip()) or int(ap.get("interval_seconds") or 0) > 0
    )


# ── CRUD ────────────────────────────────────────────────────────────────

_FIELDS = ("name", "description", "trigger_type", "cron", "interval_seconds",
           "webhook_platform", "webhook_event", "goal_template", "repo", "agent",
           "enabled", "skip_if_running")


def create_autopilot(**fields) -> dict:
    ap = {k: fields.get(k) for k in _FIELDS}
    ap["id"] = f"ap-{uuid4().hex[:8]}"
    now = _now()
    ap["enabled"] = int(fields.get("enabled", 1))
    ap["skip_if_running"] = int(fields.get("skip_if_running", 1))
    ap["interval_seconds"] = int(fields.get("interval_seconds") or 0)
    for k in ("name", "description", "trigger_type", "cron", "webhook_platform",
              "webhook_event", "goal_template", "repo", "agent"):
        ap[k] = ap.get(k) or ("" if k != "trigger_type" else "schedule")
    ap["next_run"] = compute_next_run(ap, datetime.now(timezone.utc)) if is_schedule(ap) else None
    conn = get_conn()
    conn.execute(
        """INSERT INTO autopilots
           (id, name, description, trigger_type, cron, interval_seconds,
            webhook_platform, webhook_event, goal_template, repo, agent,
            enabled, skip_if_running, next_run, run_count, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)""",
        (ap["id"], ap["name"], ap["description"], ap["trigger_type"], ap["cron"],
         ap["interval_seconds"], ap["webhook_platform"], ap["webhook_event"],
         ap["goal_template"], ap["repo"], ap["agent"], ap["enabled"],
         ap["skip_if_running"], ap["next_run"], now, now),
    )
    conn.commit()
    conn.close()
    return get_autopilot(ap["id"])


def get_autopilot(ap_id: str) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute("SELECT * FROM autopilots WHERE id = ?", (ap_id,)).fetchone()
    conn.close()
    return _dict(row)


def list_autopilots(enabled: Optional[bool] = None) -> List[dict]:
    conn = get_conn()
    if enabled is None:
        rows = conn.execute("SELECT * FROM autopilots ORDER BY created_at DESC").fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM autopilots WHERE enabled = ? ORDER BY created_at DESC",
            (int(enabled),),
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def update_autopilot(ap_id: str, **fields) -> Optional[dict]:
    updates = {k: v for k, v in fields.items() if k in _FIELDS and v is not None}
    if "interval_seconds" in updates:
        updates["interval_seconds"] = int(updates["interval_seconds"])
    if "enabled" in updates:
        updates["enabled"] = int(updates["enabled"])
    if "skip_if_running" in updates:
        updates["skip_if_running"] = int(updates["skip_if_running"])
    if updates:
        cols = ", ".join(f"{k} = ?" for k in updates)
        conn = get_conn()
        conn.execute(f"UPDATE autopilots SET {cols}, updated_at = ? WHERE id = ?",
                     (*updates.values(), _now(), ap_id))
        conn.commit()
        conn.close()
    # a schedule change moves the next fire time; a non-schedule clears it
    ap = get_autopilot(ap_id)
    if ap:
        nxt = compute_next_run(ap, datetime.now(timezone.utc)) if is_schedule(ap) else None
        _set_next_run(ap_id, nxt)
    return get_autopilot(ap_id)


def set_enabled(ap_id: str, enabled: bool) -> Optional[dict]:
    return update_autopilot(ap_id, enabled=int(bool(enabled)))


def delete_autopilot(ap_id: str) -> bool:
    conn = get_conn()
    cur = conn.execute("DELETE FROM autopilots WHERE id = ?", (ap_id,))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def _set_next_run(ap_id: str, next_run: Optional[str]) -> None:
    conn = get_conn()
    conn.execute("UPDATE autopilots SET next_run = ?, updated_at = ? WHERE id = ?",
                 (next_run, _now(), ap_id))
    conn.commit()
    conn.close()


def record_fire(ap_id: str, task_id: str) -> None:
    conn = get_conn()
    conn.execute(
        "UPDATE autopilots SET last_run = ?, last_task_id = ?, "
        "run_count = run_count + 1, updated_at = ? WHERE id = ?",
        (_now(), task_id, _now(), ap_id),
    )
    conn.commit()
    conn.close()


# ── firing ──────────────────────────────────────────────────────────────

def render_template(tmpl: str, context: dict) -> str:
    """Substitute {{ a.b.c }} from a (possibly nested) context dict. Missing
    fields render empty. No code evaluation."""
    def repl(m):
        cur = context
        for part in m.group(1).strip().split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
            if cur is None:
                return ""
        return str(cur)
    return re.sub(r"\{\{\s*([^}]+?)\s*\}\}", repl, tmpl or "")


def _make_title(ap: dict, context: Optional[dict] = None) -> Optional[str]:
    """Build a human-readable display title for a task fired by this autopilot.

    Schedule: ``"name · 2026-08-09"``.
    Webhook:  ``"name: event"``, or just the name if no event key.
    Truncated to 60 chars."""
    name = (ap.get("name") or "").strip()
    if not name:
        return None
    tp = ap.get("trigger_type", "")
    if tp == "schedule":
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        title = f"{name} · {date_str}"
    elif tp == "webhook":
        if context:
            platform = ap.get("webhook_platform", "")
            key = event_key(platform, context)
        else:
            key = ""
        title = f"{name}: {key}" if key else name
    else:
        return None
    if len(title) > 60:
        title = title[:59] + "…"
    return title


def _blocked_by_limits(agent_name: str) -> bool:
    """True when every configured runner for the needed classes is at a limit
    or cooling down after a provider fault. No runner rows at all (a minimal
    test install) is not an outage — those tasks fail visibly elsewhere."""
    from core import model_classes
    names = [agent_name] if agent_name else ["orchestrator", "engineer"]
    for name in names:
        choice = model_classes.choose(name)
        if choice.runner is None and choice.skipped:
            return True
    return False


def fire(ap: dict, context: Optional[dict] = None) -> Optional[str]:
    """Create a task from the autopilot and wake the orchestrator. Returns the
    task id, or None if skipped (previous run still in flight or providers are
    parked at their limits)."""
    context = context or {}
    from core import store
    from core.orchestrator import emit

    if _blocked_by_limits(ap.get("agent") or ""):
        logger.info("autopilot %s: skip — no usable runner (limits/cooldown)",
                    ap["name"])
        return None

    if ap.get("skip_if_running") and ap.get("last_task_id"):
        prev = store.get_task(ap["last_task_id"])
        if prev and prev["status"] not in _TERMINAL:
            logger.info("autopilot %s: skip — prev task %s still %s",
                        ap["name"], prev["id"], prev["status"])
            return None

    goal = render_template(ap.get("goal_template", ""), context).strip() or ap["name"]
    title = _make_title(ap, context)
    task = store.create_task(goal, ap.get("repo") or "", agent=ap.get("agent") or None,
                             title=title, origin=f"autopilot:{ap['id']}")
    emit(task["id"], "created")
    record_fire(ap["id"], task["id"])
    logger.info("autopilot %s fired -> task %s", ap["name"], task["id"])
    return task["id"]


# ── webhook triggers ────────────────────────────────────────────────────

def event_key(platform: str, payload: dict) -> str:
    """A short string identifying the event, for the optional webhook_event
    filter. github: action; gitlab: object_kind; jira: webhookEvent."""
    payload = payload or {}
    if platform == "github":
        return str(payload.get("action") or "")
    if platform == "gitlab":
        return str(payload.get("object_kind") or "")
    if platform == "jira":
        return str(payload.get("webhookEvent") or "")
    return ""


def fire_webhook_autopilots(platform: str, payload: dict) -> list:
    """Fire every enabled webhook autopilot matching this platform + event
    filter, rendering the goal template against the payload. Returns the fires."""
    key = event_key(platform, payload).lower()
    fired = []
    for ap in list_autopilots(enabled=True):
        if ap.get("trigger_type") != "webhook":
            continue
        if ap.get("webhook_platform") and ap["webhook_platform"] != platform:
            continue
        filt = (ap.get("webhook_event") or "").strip().lower()
        if filt and filt not in key:
            continue
        tid = fire(ap, context=payload or {})
        if tid:
            fired.append({"autopilot": ap["id"], "task_id": tid})
    return fired


# ── tick loop ───────────────────────────────────────────────────────────

def reconcile_next_runs() -> None:
    """On boot, recompute next_run for schedule autopilots from *now* — missed
    fires while the daemon was down are skipped, never replayed."""
    now = datetime.now(timezone.utc)
    for ap in list_autopilots(enabled=True):
        if is_schedule(ap):
            _set_next_run(ap["id"], compute_next_run(ap, now))


def tick_once() -> int:
    """Fire every due schedule autopilot once; advance its next_run regardless
    of fire/skip so a due one can't spam every tick. Returns how many fired."""
    now_iso = _now()
    fired = 0
    for ap in list_autopilots(enabled=True):
        if not is_schedule(ap):
            continue
        if ap.get("next_run") and ap["next_run"] <= now_iso:
            try:
                if fire(ap):
                    fired += 1
            except Exception:  # noqa: BLE001
                logger.exception("autopilot %s: fire failed", ap["id"])
            _set_next_run(ap["id"], compute_next_run(ap, datetime.now(timezone.utc)))
    return fired


def next_due_at() -> Optional[str]:
    """UTC ISO time the soonest enabled schedule autopilot fires next, or None."""
    conn = get_conn()
    row = conn.execute("""SELECT next_run FROM autopilots
                           WHERE enabled = 1 AND next_run != ''
                        ORDER BY next_run ASC LIMIT 1""").fetchone()
    conn.close()
    return row["next_run"] if row else None


async def run_forever() -> None:
    """Daemon background loop: reconcile on boot, then fire due autopilots every
    autopilot_tick_seconds."""
    import asyncio
    from core import heartbeat
    from core.config import get_config

    tick = int(get_config("autopilot_tick_seconds", 30) or 30)
    heartbeat.register("autopilot", every=tick, note="firing due automations")
    try:
        reconcile_next_runs()
    except Exception:  # noqa: BLE001
        logger.exception("autopilot: reconcile_on_boot failed")
    while True:
        try:
            # tick_once fires tasks synchronously (store writes, emit) — off
            # the loop, so a slow fire cannot stall every other coroutine.
            fired = await asyncio.to_thread(tick_once)
            heartbeat.beat("autopilot",
                           note=(f"fired {fired}" if fired else "nothing due"),
                           next_due=next_due_at() or "")
        except Exception:  # noqa: BLE001
            logger.exception("autopilot: tick failed")
        await asyncio.sleep(tick)
