"""Task + Thread store — the entire domain model of the orchestrator system.

Two entities, no state machines:

    tasks    { id, goal, repo, status, created_at, updated_at }
    messages { id, task_id, seq, author, kind, text, attachment, created_at }

A Task is a goal plus a thread of messages. Everyone — orchestrator, workers,
humans — does exactly one thing: post a message to a task. The thread is the
single source of truth: it is the orchestrator's memory, the human channel, the
worker coordination surface, and the record of produced artifacts.

Status is a tiny enum the orchestrator sets directly (single writer → no FSM).
"""
import re
from datetime import datetime, timezone
from typing import List, Optional
from uuid import uuid4

from .db import get_conn

# A task's whole lifecycle. No transition table — the orchestrator owns it.
#   waiting  parked for a HUMAN: a question, a budget, a stuck runner.
#   paused   interrupted, with nothing asked of anyone — see PAUSE_KINDS.
VALID_STATUSES = ("active", "waiting", "paused", "done", "failed")

# Why a task is paused, and so what resumes it:
#   closed   Sisyphus was closed mid-run — resumes when it opens again.
#   limits   every runner its agent may use is at a subscription limit —
#            resumes when a window resets (core.limits).
#   budget   daily spend cap reached — resumes when the day resets.
#   stopped  you pressed Stop — resumes when you press Resume (or reply).
PAUSE_KINDS = ("closed", "limits", "budget", "stopped")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id         TEXT PRIMARY KEY,
    goal       TEXT NOT NULL,
    repo       TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'active',
    parent_id  TEXT REFERENCES tasks(id),   -- NULL = top-level; set = child (a tree)
    agent      TEXT,                          -- pinned handling agent; NULL = orchestrator dispatches
    base_branch TEXT,                         -- branch to cut the task branch from (NULL = repo default)
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL REFERENCES tasks(id),
    seq        INTEGER NOT NULL,          -- 1..N monotonic per task
    author     TEXT NOT NULL,             -- orchestrator | <role> | human | system
    kind       TEXT NOT NULL DEFAULT 'note',  -- note|question|answer|result|view|worker_started|worker_finished
    text       TEXT NOT NULL DEFAULT '',
    attachment TEXT,                       -- optional filename on disk in the task dir
    created_at TEXT NOT NULL,
    UNIQUE(task_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_messages_task ON messages(task_id, seq);
-- Task numbers live here, not in MAX(key) over the tasks themselves: a key
-- said out loud, or written into a commit message, must never come back
-- pointing at a different task because the first one was deleted.
CREATE TABLE IF NOT EXISTS key_counters (
    prefix TEXT PRIMARY KEY,
    last   INTEGER NOT NULL
);
-- Every status change, as it happens. The tasks row only ever held the
-- current status, so "when did this start waiting, and how long did it sit"
-- had to be reconstructed from thread prose. Kept out of `messages` on
-- purpose: the thread is the prompt, and history is not something an agent
-- needs to read.
CREATE TABLE IF NOT EXISTS task_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL REFERENCES tasks(id),
    at          TEXT NOT NULL,
    from_status TEXT,
    to_status   TEXT NOT NULL,
    cause       TEXT
);
CREATE INDEX IF NOT EXISTS idx_task_events_task ON task_events(task_id, id);
"""


def init_store(conn) -> None:
    """Create the tasks/messages schema on an existing connection (called from
    ``core.db.init_db``)."""
    conn.executescript(_SCHEMA)
    _migrate(conn)


def _migrate(conn) -> None:
    """Additive column migrations for DBs created before a field existed.
    SQLite ADD COLUMN is a no-op-safe way to evolve the schema; each guarded by
    a column-presence check so it's idempotent."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if "parent_id" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN parent_id TEXT REFERENCES tasks(id)")
    if "agent" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN agent TEXT")
    if "base_branch" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN base_branch TEXT")
    if "title" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN title TEXT")
    if "pause_kind" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN pause_kind TEXT")
    if "key" not in cols:
        # A task the human can say out loud. "task-8466db18" is a machine's
        # name: unreadable, unrepeatable, and impossible to tell from the one
        # above it at a glance. Existing tasks are numbered in the order they
        # were created, so a backfilled key means the same thing as a new one.
        conn.execute("ALTER TABLE tasks ADD COLUMN key TEXT")
        rows = conn.execute("SELECT id, repo FROM tasks ORDER BY created_at, rowid").fetchall()
        counters: dict = {}
        for r in rows:
            prefix = key_prefix(r["repo"])
            counters[prefix] = counters.get(prefix, 0) + 1
            conn.execute("UPDATE tasks SET key = ? WHERE id = ?",
                         (f"{prefix}-{counters[prefix]}", r["id"]))
        for prefix, last in counters.items():
            conn.execute("INSERT INTO key_counters (prefix, last) VALUES (?, ?) "
                         "ON CONFLICT(prefix) DO UPDATE SET last = max(last, excluded.last)",
                         (prefix, last))
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_key ON tasks(key)")
    if "origin" not in cols:
        # Who asked for this task: NULL for a person, "autopilot:<id>" for an
        # automation. fire() never recorded it, so the board inferred it by
        # matching titles against automation names — which broke the moment an
        # automation was renamed and could never tell a person's task that
        # happened to share a name. Existing rows are matched ONCE, here, and
        # no title is parsed for this again.
        conn.execute("ALTER TABLE tasks ADD COLUMN origin TEXT")
    if "no_result_role" not in cols:
        # How many times in a row this task's runs on one role ended without
        # delivering a result (worker vanished / timeout / ended without
        # reporting). Persisted — not re-derived from the thread, which phrases
        # "vanished" and "orphaned" endings without naming the role — so every
        # re-roll path feeds the SAME counter (see core.orchestrator's
        # escalation ladder: switch runner at 2, pause with a message at 3).
        conn.execute("ALTER TABLE tasks ADD COLUMN no_result_role TEXT")
    if "no_result_streak" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN no_result_streak INTEGER "
                     "NOT NULL DEFAULT 0")
        has_autopilots = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='autopilots'").fetchone()
        if has_autopilots:
            for ap in conn.execute("SELECT id, name FROM autopilots").fetchall():
                conn.execute(
                    "UPDATE tasks SET origin = ? WHERE origin IS NULL AND "
                    "(title = ? OR title LIKE ? OR title LIKE ?)",
                    (f"autopilot:{ap['id']}", ap["name"], f"{ap['name']} · %", f"{ap['name']}: %"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dict(row) -> Optional[dict]:
    return dict(row) if row is not None else None


# ── Tasks ───────────────────────────────────────────────────────────────


def key_prefix(repo: str) -> str:
    """The short, stable, spoken-aloud prefix for a repo's task keys:
    "sisyphus" → SIS, "ios-app" → IOS, no repo → TSK. Letters only, so a repo
    named with dots or dashes still yields something pronounceable."""
    letters = "".join(c for c in (repo or "") if c.isalpha())
    return (letters[:3].upper() or "TSK")


def _next_key(conn, repo: str) -> str:
    """Next key for *repo*, from the counter table. Numbers run per prefix and
    are never reused: deleting SIS-2 does not hand SIS-2 to the next task."""
    prefix = key_prefix(repo)
    conn.execute(
        "INSERT INTO key_counters (prefix, last) VALUES (?, 1) "
        "ON CONFLICT(prefix) DO UPDATE SET last = last + 1",
        (prefix,),
    )
    last = conn.execute("SELECT last FROM key_counters WHERE prefix = ?", (prefix,)).fetchone()["last"]
    return f"{prefix}-{last}"


def task_display_title(task: dict) -> str:
    """Return the human-readable display title for a task."""
    if task.get("title"):
        return task["title"]
    goal = task.get("goal", "")
    first_line = goal.split("\n", 1)[0].strip()
    if len(first_line) > 80:
        return first_line[:80] + "…"
    return first_line


def jira_key(task: dict) -> Optional[str]:
    """Extract the Jira key from a task's origin. Returns 'KEY' from origin
    'jira:KEY', or None if the task is not from Jira."""
    origin = task.get("origin") or ""
    if origin.startswith("jira:"):
        return origin[5:]  # Strip "jira:" prefix
    return None


def create_task(goal: str, repo: str = "", status: str = "active",
                parent_id: Optional[str] = None, agent: Optional[str] = None,
                base_branch: Optional[str] = None,
                title: Optional[str] = None, origin: Optional[str] = None) -> dict:
    task_id = f"task-{uuid4().hex[:8]}"
    now = _now()
    conn = get_conn()
    key = _next_key(conn, repo)
    conn.execute(
        "INSERT INTO tasks (id, goal, repo, status, parent_id, agent, base_branch, title, key, "
        "origin, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, goal, repo, status, parent_id, agent or None, base_branch or None, title or None,
         key, origin or None, now, now),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    conn.close()
    return _dict(row)


def get_task(task_id: str) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    conn.close()
    return _dict(row)


def list_tasks(status: Optional[str] = None) -> List[dict]:
    conn = get_conn()
    if status:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE status = ? ORDER BY created_at DESC", (status,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM tasks ORDER BY created_at DESC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def child_counts() -> dict:
    """{parent_id: (total, done)} for every parent that has children, in one
    query. The board used to ask list_children() once per row — on a board of
    162 tasks that was 162 connections and 162 statements per refresh, to
    learn that almost none of them have children at all."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT parent_id, COUNT(*) AS n, SUM(status = 'done') AS done "
        "FROM tasks WHERE parent_id IS NOT NULL GROUP BY parent_id"
    ).fetchall()
    conn.close()
    return {r["parent_id"]: (r["n"], r["done"] or 0) for r in rows}


def list_children(parent_id: str) -> List[dict]:
    """Child tasks of a fan-out parent, oldest first. Empty for a leaf task."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM tasks WHERE parent_id = ? ORDER BY created_at ASC", (parent_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def set_status(task_id: str, status: str, cause: Optional[str] = None,
               pause_kind: Optional[str] = None) -> None:
    """Move a task to *status*, and record the move when it is one. Setting a
    task to the status it already has is not an event and leaves no trace.
    A pause carries its kind (PAUSE_KINDS); any other status clears it."""
    if status not in VALID_STATUSES:
        raise ValueError(f"invalid status {status!r}; must be one of {VALID_STATUSES}")
    if status == "paused" and pause_kind not in PAUSE_KINDS:
        raise ValueError(f"a pause needs its kind, one of {PAUSE_KINDS}; got {pause_kind!r}")
    now = _now()
    conn = get_conn()
    row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
    conn.execute("UPDATE tasks SET status = ?, updated_at = ?, pause_kind = ? WHERE id = ?",
                 (status, now, pause_kind if status == "paused" else None, task_id))
    if row is not None and row["status"] != status:
        conn.execute(
            "INSERT INTO task_events (task_id, at, from_status, to_status, cause) VALUES (?, ?, ?, ?, ?)",
            (task_id, now, row["status"], status, cause))
    conn.commit()
    conn.close()


def list_events(task_id: str) -> List[dict]:
    """The recorded status changes of a task, oldest first. Empty for a task
    whose changes all happened before events were recorded (2026-09-22)."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT at, from_status, to_status, cause FROM task_events WHERE task_id = ? ORDER BY id",
        (task_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── No-result escalation counter ────────────────────────────────────────
# Persisted per task so every path that re-rolls after a run ended without a
# result — worker.py's timeout fallback, the watchdog's vanished handler,
# reconcile_on_boot's orphans, a startup failure — feeds the SAME counter. The
# orchestrator reads it to escalate: switch runner after NO_RESULT_SWITCH_AFTER,
# pause with a message after NO_RESULT_PAUSE_AFTER.


def get_no_result_streak(task_id: str) -> tuple:
    """(role, count): how many consecutive runs of one role have ended without
    delivering a result. (None, 0) when there is no streak."""
    conn = get_conn()
    row = conn.execute(
        "SELECT no_result_role, no_result_streak FROM tasks WHERE id = ?",
        (task_id,)).fetchone()
    conn.close()
    if not row:
        return (None, 0)
    return (row["no_result_role"], row["no_result_streak"] or 0)


def bump_no_result(task_id: str, role: str) -> int:
    """Record one more consecutive no-result ending for *role*. A different
    role starts a fresh streak of 1; the same role continues it. Returns the
    new count."""
    cur_role, n = get_no_result_streak(task_id)
    n = n + 1 if cur_role == role else 1
    conn = get_conn()
    conn.execute(
        "UPDATE tasks SET no_result_role = ?, no_result_streak = ? WHERE id = ?",
        (role, n, task_id))
    conn.commit()
    conn.close()
    return n


def reset_no_result(task_id: str) -> None:
    """A run delivered a result (or a human answered) — the consecutive
    no-result streak is over."""
    conn = get_conn()
    conn.execute(
        "UPDATE tasks SET no_result_role = NULL, no_result_streak = 0 WHERE id = ?",
        (task_id,))
    conn.commit()
    conn.close()


def find_task_by_mr(url: str) -> Optional[dict]:
    """Find the task whose thread opened a merge request at *url* — how an
    incoming forge webhook (CI, review, merge) maps back to a task."""
    if not url:
        return None
    conn = get_conn()
    row = conn.execute(
        "SELECT task_id FROM messages WHERE kind = 'mr' AND text LIKE ? "
        "ORDER BY seq DESC LIMIT 1",
        (f"%{url}%",),
    ).fetchone()
    conn.close()
    return get_task(row["task_id"]) if row else None


def task_tree(task_id: str) -> List[str]:
    """A task id plus all of its descendant task ids (fan-out children, and
    theirs). Used so deletion reclaims a whole subtree's disk/sessions, not just
    the root. Depth is capped at one level today, but this recurses regardless."""
    ids = [task_id]
    for child in list_children(task_id):
        ids.extend(task_tree(child["id"]))
    return ids


def delete_task(task_id: str) -> bool:
    """Delete a task, its whole thread, and any descendant tasks + threads
    (fan-out children cascade). Returns True if the root task existed. Disk
    (worktrees, run logs, attachments) is reclaimed per node by the caller via
    core.worker.cleanup_task — this only touches the database."""
    ids = task_tree(task_id)
    conn = get_conn()
    placeholders = ",".join("?" * len(ids))
    conn.execute(f"DELETE FROM messages WHERE task_id IN ({placeholders})", ids)
    cur = conn.execute(f"DELETE FROM tasks WHERE id IN ({placeholders})", ids)
    conn.commit()
    existed = cur.rowcount > 0
    conn.close()
    return existed


# ── Messages (the thread) ───────────────────────────────────────────────


def post_message(
    task_id: str,
    author: str,
    kind: str = "note",
    text: str = "",
    attachment: Optional[str] = None,
) -> dict:
    """Append one message to a task's thread. ``seq`` is allocated atomically in
    a single statement under SQLite's write lock (no read-then-write race)."""
    now = _now()
    conn = get_conn()
    try:
        cur = conn.execute(
            """
            INSERT INTO messages (task_id, seq, author, kind, text, attachment, created_at)
            VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM messages WHERE task_id = ?), ?, ?, ?, ?, ?)
            """,
            (task_id, task_id, author, kind, text, attachment, now),
        )
        conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now, task_id))
        if kind in ("result", "answer"):
            # A delivered run (kind=result) or a human reply (kind=answer) ends
            # the consecutive no-result streak — the orchestrator's escalation
            # ladder starts counting afresh from the next ending.
            conn.execute(
                "UPDATE tasks SET no_result_role = NULL, no_result_streak = 0 "
                "WHERE id = ?", (task_id,))
        conn.commit()
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _dict(row)
    finally:
        # An exception mid-transaction (e.g. an FK violation) must not leak an
        # open write transaction — the next writer would block on busy_timeout.
        conn.close()


def get_thread(task_id: str) -> List[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM messages WHERE task_id = ? ORDER BY seq ASC", (task_id,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _keep_in_window(m: dict) -> bool:
    """Which older messages survive windowing: the load-bearing ones — every
    orchestrator decision/question, human reply, worker lifecycle event, and
    any worker outcome/artifact (result / commit / mr / attachment). Only a
    worker's routine progress notes are collapsible."""
    if m["author"] in ("orchestrator", "human", "system"):
        return True
    if m["kind"] in ("result", "commit", "mr"):
        return True
    return bool(m["attachment"])


# Orchestrator notes carry a leading "[action]" tag (see core/orchestrator.py
# where decisions are posted as f"[{decision.action}] {decision.why}"). Only
# the actions that are pure plumbing hide in the machinery lane — anything
# else (done/fail/ask_human/error/spawn_task, or an untagged note) is shown.
_ORCH_MACHINERY_TAGS = ("spawn_worker", "note", "noop")
_ORCH_TAG_RE = re.compile(r"^\[([a-z_]+)\]")


def message_lane(m: dict) -> str:
    """Classify a thread message for the human UI: ``"dialogue"`` (styled
    bubble) or ``"machinery"`` (lifecycle noise, collapsed into a thin run).

    Sibling of :func:`_keep_in_window`, but for a different reader: that one
    bounds the LLM prompt window; this one decides what a *human* sees
    expanded. Kind-driven with an author fallback — the author set is
    open-ended (custom agents like ``mr-reviewer`` exist), so unknown kinds
    and authors fail open into dialogue: never hide what we don't recognize."""
    kind = m.get("kind") or ""
    author = m.get("author") or ""

    # Conversation proper — plus "commit", which stays in the dialogue flow
    # (the template renders it as a thin single line).
    if kind in ("answer", "question", "result", "mr", "plan", "external",
                "child_finished", "commit", "view"):
        return "dialogue"

    # Worker lifecycle bookkeeping.
    if kind in ("worker_started", "worker_queued", "worker_finished"):
        return "machinery"

    if kind == "note":
        if author == "system":
            return "machinery"          # merge/land/reopen bookkeeping
        if author == "orchestrator":
            tag = _ORCH_TAG_RE.match(m.get("text") or "")
            if tag and tag.group(1) in _ORCH_MACHINERY_TAGS:
                return "machinery"
            return "dialogue"           # decisions, errors — and untagged notes
        # A worker: a note carrying an artifact is part of its narrative;
        # plain progress chatter collapses.
        return "dialogue" if m.get("attachment") else "machinery"

    return "dialogue"                   # unknown kind — fail open, never hide


def render_thread(task_id: str, for_prompt: bool = False,
                  max_messages: int = 40, tail: int = 20) -> str:
    """Compact transcript of a task.

    Default (for_prompt=False): the full thread — used for the UI/API and human
    reading. The board *is* the orchestrator's memory — this is how it re-reads it.

    for_prompt=True bounds the tokens on a long task: once past *max_messages*,
    the older head is windowed — every decision, question, human reply, and
    worker outcome kept verbatim; routine progress notes collapsed to a count —
    and the last *tail* messages are always kept verbatim. Deterministic, no
    extra model call."""
    task = get_task(task_id)
    if not task:
        return f"(unknown task {task_id})"

    def _line(m):
        att = f"  [attachment: {m['attachment']}]" if m["attachment"] else ""
        return f"{m['seq']}. [{m['author']}/{m['kind']}] {m['text']}{att}"

    # The FULL goal, never the display title: this header is what the
    # orchestrator (and any thread reader) sees as the task statement.
    header = [f"Task: {task['goal']}", f"Status: {task['status']}", "---"]
    msgs = get_thread(task_id)

    if not (for_prompt and len(msgs) > max_messages):
        lines = header + [_line(m) for m in msgs]
        if not msgs:
            lines.append("(no messages yet)")
        return "\n".join(lines)

    head, recent = msgs[:-tail], msgs[-tail:]
    out = list(header)
    omitted = 0
    for m in head:
        if _keep_in_window(m):
            if omitted:
                out.append(f"… ({omitted} routine progress notes omitted) …")
                omitted = 0
            out.append(_line(m))
        else:
            omitted += 1
    if omitted:
        out.append(f"… ({omitted} routine progress notes omitted) …")
    out.append("--- recent ---")
    out += [_line(m) for m in recent]
    return "\n".join(out)


_URL_RE = re.compile(r"https?://\S+")


def result_view(task_id: str) -> dict:
    """A structured, actionable summary derived from the thread — for the UI's
    Result card. No new schema; just reads the messages workers already post:
    the final result summary, any commits, and the change (a forge MR/PR URL or
    a local diff patch)."""
    task = get_task(task_id)
    thread = get_thread(task_id)
    results = [m for m in thread if m["kind"] == "result"]
    commits = [m["text"] for m in thread if m["kind"] == "commit"]
    mrs = [m for m in thread if m["kind"] == "mr"]

    change = None
    if mrs:
        m = mrs[-1]
        url = _URL_RE.search(m["text"] or "")
        change = {
            "text": m["text"],
            "attachment": m["attachment"],           # local diff patch, if any
            "url": url.group(0) if url else None,     # forge MR/PR link, if any
        }

    return {
        "status": task["status"] if task else None,
        "summary": results[-1]["text"] if results else None,
        "commits": commits,
        "change": change,
    }
