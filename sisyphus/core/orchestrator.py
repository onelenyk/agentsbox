"""The orchestrator — a cold function: (thread + event) -> one decision.

There is no live orchestrator process and no state machine. Every event
triggers exactly one pass: read the task's thread, ask an LLM for ONE bounded
action, post the rationale, execute the action, done. Continuity comes
entirely from re-reading the thread — a daemon restart just means the next
event starts a fresh pass with the same memory (see reconcile_on_boot).

The orchestrator never judges a worker's output itself — "is this good/done?"
is expressed as spawn_worker(role="reviewer", ...), whose verdict comes back
as the next worker_finished event.
"""
import asyncio
import logging
import threading
from collections import deque
from dataclasses import dataclass
from typing import Awaitable, Callable, Literal, Optional

from pydantic import BaseModel, ValidationError

from . import heartbeat, notify, store
from .worker import spawn_worker

logger = logging.getLogger(__name__)

# The whole orchestrator vocabulary. It never grows without also growing the
# system prompt below — there is no other way to act on a task.
Action = Literal["spawn_worker", "spawn_task", "ask_human", "answer", "note", "done", "fail", "noop"]

MAX_PASSES = 25              # per-task budget — a runaway task fails loudly
DEFAULT_MAX_WORKER_RUNS = 12 # stop retry spirals (a task with 13 starts burned $5+)
MAX_CONSECUTIVE_REPEATS = 3  # thrash circuit breaker
# The noop of a task parked until a subscription window resets. It repeats
# verbatim on every resume that finds the window still shut, and that is waiting,
# not thrash: the breaker failed task-733dc5c6 after six of them.
LIMIT_WAIT_WHY = "waiting for a subscription window to reset"
DEFAULT_DAILY_BUDGET_USD = 10.0   # applies when config carries no daily_budget_usd at all
DEFAULT_TASK_TOKEN_BUDGET = 500_000   # zero-cost providers still need a runaway guard
DEFAULT_DAILY_TOKEN_BUDGET = 2_000_000


class Subtask(BaseModel):
    goal: str
    repo: str = ""   # empty = another repo-less child (nested planning)


class Decision(BaseModel):
    action: Action
    why: str = ""
    role: Optional[str] = None
    instruction: Optional[str] = None
    question: Optional[str] = None
    text: Optional[str] = None                 # for answer (the reply to the human)
    reason: Optional[str] = None
    subtasks: Optional[list[Subtask]] = None   # for spawn_task (fan-out)
    device: Optional[str] = None               # spawn_worker: android | ios, for a device agent


@dataclass
class Event:
    task_id: str
    type: str  # created | worker_finished | human_replied | continue | external | child_finished


_queue: Optional["asyncio.Queue[Event]"] = None
_loop: Optional["asyncio.AbstractEventLoop"] = None
_loop_thread: Optional[int] = None


def _get_queue() -> "asyncio.Queue[Event]":
    global _queue
    if _queue is None:
        _queue = asyncio.Queue()
    return _queue


def queue_depth() -> int:
    """How many events are waiting for a dispatcher pass. 0 with the loop idle
    is the normal, healthy reading."""
    try:
        return _get_queue().qsize()
    except RuntimeError:
        return 0             # no running loop — nothing is dispatching anyway


def reset_queue() -> None:
    """Test helper — drop the queue/gate so fresh ones bind to the current loop."""
    global _queue, _worker_gate, _loop, _loop_thread
    _queue = None
    _worker_gate = None
    _loop = None
    _loop_thread = None


# Global cap on concurrently-running worker subprocesses. Per-task double-spawn
# is already prevented by _worker_in_flight; this bounds total parallelism so a
# fan-out (or many tasks) can't launch unbounded opencode processes at once.
class _PriorityGate:
    """A semaphore that wakes review waiters before everyone else.

    With two slots and a stream of engineers, a queued reviewer used to wait
    ~10 minutes behind long engineering runs — the cheap, read-only step that
    unblocks a whole task sat at the back of a FIFO. Same total cap as before;
    only the wake order changes. Single-loop asyncio: no locking needed."""

    def __init__(self, n: int):
        self._free = max(1, n)
        self._waiters = {True: deque(), False: deque()}   # high? → futures

    async def acquire(self, high: bool = False) -> None:
        if self._free > 0 and not self._waiters[True] and not self._waiters[False]:
            self._free -= 1
            return
        fut = asyncio.get_running_loop().create_future()
        self._waiters[high].append(fut)
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.release()                      # granted, but we cannot use it
            else:
                try:
                    self._waiters[high].remove(fut)
                except ValueError:
                    pass
            raise

    def release(self) -> None:
        for high in (True, False):
            q = self._waiters[high]
            while q:
                fut = q.popleft()
                if not fut.done():
                    fut.set_result(None)            # hand the slot over directly
                    return
        self._free += 1


def _is_review_role(role: str) -> bool:
    """Review-ish workers ride the fast lane; everything else queues normally."""
    return "review" in (role or "").lower()


_worker_gate: Optional[_PriorityGate] = None


def _get_worker_gate() -> _PriorityGate:
    global _worker_gate
    if _worker_gate is None:
        from .config import get_config
        n = int(get_config("max_concurrent_workers", 2) or 2)
        _worker_gate = _PriorityGate(max(1, n))
    return _worker_gate


def emit(task_id: str, event_type: str) -> None:
    """Enqueue one event. Thread-safe: can be called from the daemon's event loop
    or from worker threads. If a loop is captured and this is called from another
    thread, uses call_soon_threadsafe; otherwise puts directly to the queue."""
    queue = _get_queue()
    item = Event(task_id, event_type)

    # If we have a captured loop and we're in a different thread, use threadsafe call
    if _loop is not None and _loop_thread is not None:
        current_thread = threading.current_thread().ident
        if current_thread != _loop_thread:
            _loop.call_soon_threadsafe(queue.put_nowait, item)
            return

    # Otherwise, call put_nowait directly (either no loop captured yet, or we're in the loop thread)
    queue.put_nowait(item)


async def dispatch_forever() -> None:
    """The daemon's background consumer: pull one event, run one orchestrator
    pass, forever. Started once at app startup (web/routes.py)."""
    global _loop, _loop_thread
    _loop = asyncio.get_running_loop()
    _loop_thread = threading.current_thread().ident

    queue = _get_queue()
    heartbeat.register("dispatcher", kind="event", every=0,
                       note="waiting for an event")
    while True:
        event = await queue.get()
        try:
            await handle_event(event.task_id, event.type)
            heartbeat.beat("dispatcher", note=f"last: {event.type} · {event.task_id}")
        except Exception as exc:
            logger.exception(
                "orchestrator pass failed for task %s (event=%s)", event.task_id, event.type
            )
            await _fail_on_error(event.task_id, exc)


# The orchestrator is itself an Agent (seeded into the agents table). Its
# persona is the decision doctrine below; its tools are the decision tools it
# calls (one per pass) — served by web/agent_mcp.py, scoped by its agent token.
# There is NO direct model HTTP anywhere: the decision comes from a local CLI
# session, exactly like a worker's.
ORCHESTRATOR_TOOLS = [
    "get_context", "decide_spawn_worker", "decide_spawn_task",
    "decide_ask_human", "decide_answer", "decide_complete", "decide_fail", "decide_note",
]

ORCHESTRATOR_PERSONA = """You are the Sisyphus orchestrator. You coordinate work \
on a task by choosing exactly ONE next action per turn. You never do the work \
yourself, and you never judge whether a worker's output is good enough — delegate \
that to a reviewer worker instead.

The daemon runs without a human in the loop. If a competent implementer would \
have to make a significant assumption about scope, behavior, or a tradeoff, \
call decide_fail with the concrete question and missing information — do not \
guess and do not ask a human to answer later. Smaller assumptions are not \
failures; pass them to the worker in the instruction so it can name them in \
its restatement.

Read the task thread, then CALL exactly one decision tool:
- decide_spawn_worker(agent, instruction, why) — run a worker agent
  (e.g. "explorer", "engineer", "reviewer") on the task.
- decide_spawn_task(subtasks, why) — fan out across repos: one child task per
  {repo, goal}. Use when the work spans separate codebases (e.g. a ticket needing
  an iOS and an Android implementation). A worker's "plan" message lists the
  proposed splits — turn it into subtasks. Children report back as
  "[<status>] child ..." messages; a task whose children are all done is itself
  done (no separate reviewer needed); if any child failed, spawn a fix-child.
- decide_ask_human(question, why) — fail the task and record the missing decision.
- decide_answer(text, why) — answer the human in the thread and finish the task.
  For a goal that ASKS something ("how do I…", "why does…", "what happens if…")
  rather than asking for a change. Spawn a worker first if the answer needs
  reading the code — instruct it to investigate and ANSWER in its result,
  changing no files — then pass that answer on with this. A question answered
  needs no branch, no merge request and no reviewer; shipping a document
  instead makes the human wait for a review of something they only asked about.
  When the answer is a lot of structured data (a list of issues, a table),
  instruct the worker to show it with show_html — the page appears in the
  task's result area — and to keep its result a short summary. Your answer
  then summarises too: the rows are already on the page, never repeat them.
- A change a person would see in the app (a UI bug, a screen, a flow) is not
  done on tests alone: after the engineer's merge request, spawn "qa" with
  `device` (android or ios — the platform the task is about) to build, install
  and check it on a device, before the reviewer. The reviewer reads its verdict;
  a FAIL goes back to the engineer.
- decide_complete(why) — the task is done. ONLY after a reviewer has APPROVED on
  the thread (or all children are done); otherwise spawn a reviewer instead. A
  branch already reviewed by its own review task counts as approved — never
  spawn a second reviewer beside it; wait for its verdict.
- decide_fail(reason, why) — the task cannot be completed.
- decide_note(text, why) — record a thought and take another turn.

Messages prefixed with "[external]" are forge events about the change you shipped
(CI results, reviews, a merge): CI failed → spawn an engineer; changes requested
→ spawn an engineer; merged → decide_complete.

"why" is always a short one-line reason. Call the tool as a real invocation, not
as text; make exactly one call, then stop."""


# Every orchestrator persona this project has shipped, by SHA-256. A stored
# persona whose hash is in here is one of ours, untouched — so an upgrade may
# replace it. Anything else is someone's own tuning and is left alone
# (core.agents._refresh_orchestrator_persona).
SHIPPED_PERSONAS = {
    "63961b0fa071a676b50995f82578e44d48c0f16b73a5157ddea54cbc480c8fab",  # to 2026-09-22
    "2ab632ca990f0468ad82e6c2c713bdafa8cad63e255615f157712ed650305b5b",  # to 2026-09-29
    "1fbb70722a8b798c90d293f16a788c3c2901f5b01deeb4b18f0093eafc6c5e93",  # to 2026-09-29 (show_html)
}


def orchestrator_agent_name() -> str:
    """The agent that decides for a task. Today the single built-in
    'orchestrator'; a hook for per-task orchestrators later."""
    from . import agents
    orchestrators = agents.list_agents(kind="orchestrator")
    return orchestrators[0]["name"] if orchestrators else "orchestrator"


DECIDER_ATTEMPTS = 3


async def _decide(task: dict, thread_text: str) -> Decision:
    """Produce one decision by running the orchestrator AGENT (a local CLI
    session) — no direct model HTTP. The agent calls exactly one decision tool,
    which records the choice; we read it back here.

    An empty or malformed run is retried before anything is parked or failed:
    one flaky model response used to send the task straight to `waiting` (four
    times in the ledger), where it sat until a human noticed — retrying is
    cheap next to that. Only exhausted retries reach the old fallbacks."""
    from .worker import spawn_decider

    from .model_classes import NoRunner

    malformed: Optional[str] = None
    for attempt in range(1, DECIDER_ATTEMPTS + 1):
        try:
            raw = await spawn_decider(task["id"], orchestrator_agent_name(), thread_text)
        except NoRunner as exc:
            # Not a question for a human: a window will reset on its own.
            _park_for_limits(task["id"], orchestrator_agent_name(), str(exc))
            return Decision(action="noop", why=LIMIT_WAIT_WHY)
        if not raw:
            malformed = None
            logger.warning("decider attempt %d/%d for %s produced no decision",
                           attempt, DECIDER_ATTEMPTS, task["id"])
            continue
        try:
            return Decision(**raw)
        except ValidationError as exc:
            malformed = str(exc)
            logger.warning("decider attempt %d/%d for %s was malformed: %s",
                           attempt, DECIDER_ATTEMPTS, task["id"], exc)

    if malformed is not None:
        return Decision(action="fail", reason=f"invalid decision: {malformed}",
                        why="malformed decision from the agent")
    return Decision(
        action="fail",
        reason=(f"decider produced no decision after {DECIDER_ATTEMPTS} attempts — "
                "check the runtime/runner before retrying this task"),
        why="decider produced no decision",
    )


def _pass_count(task_id: str) -> int:
    return sum(1 for m in store.get_thread(task_id) if m["author"] == "orchestrator")


def _budget_exceeded(task_id: str) -> Optional[str]:
    """A human-readable reason if this task (or today) has hit its $ cap, else
    None. Caps come from config; an explicit 0 disables a cap, and an unset daily cap defaults to DEFAULT_DAILY_BUDGET_USD."""
    from .config import get_config
    from . import usage

    tb = float(get_config("task_budget_usd", 0) or 0)
    if tb > 0:
        c = usage.task_cost(task_id)
        if c >= tb:
            return f"task budget reached: ${c:.4f} spent of a ${tb:.2f} cap."
    raw = get_config("task_token_budget", DEFAULT_TASK_TOKEN_BUDGET)
    tcap = float(0 if raw is None else raw)
    if tcap > 0:
        n = usage.task_tokens(task_id)
        if n >= tcap:
            return f"task token budget reached: {n:,} tokens of a {tcap:,.0f} cap."
    # The daily cap defaults ON for an autonomous system that spends money at
    # night: an absent key means $10/day, and only an explicit 0 in config —
    # a recorded operator decision — switches the check off.
    raw = get_config("daily_budget_usd", DEFAULT_DAILY_BUDGET_USD)
    db = float(0 if raw is None else raw)
    if db > 0:
        c = usage.today_cost()
        if c >= db:
            return f"daily budget reached: ${c:.4f} spent today of a ${db:.2f} cap."
    raw = get_config("daily_token_budget", DEFAULT_DAILY_TOKEN_BUDGET)
    dcap = float(0 if raw is None else raw)
    if dcap > 0:
        n = usage.today_tokens()
        if n >= dcap:
            return f"daily token budget reached: {n:,} tokens today of a {dcap:,.0f} cap."
    return None


# Substrings core.worker.py's crash/timeout fallback message always contains
# — see spawn_worker's "ended without reporting a result" post. A run isolated
# from a broken model/runner still surfaces as "agent_no_result" via launcher.
_WORKER_FAILURE_MARKERS = ("ended without reporting", "agent_no_result", "failed to start")
MAX_CONSECUTIVE_WORKER_FAILURES = 3  # catch a broken runner/config in ~3 tries, not 25


# ── No-result escalation ladder ─────────────────────────────────────────
# A role whose runs keep ending without a result is likely pointed at a broken
# runner/config — and blindly re-rolling onto the SAME runner just spends runs
# (task-f8d07317 rolled eight times before succeeding; task-97a05500 failed
# both retries). Escalate instead:
#   NO_RESULT_SWITCH_AFTER in a row  → the next attempt runs on the NEXT runner
#                                      option of the role's model class.
#   NO_RESULT_PAUSE_AFTER in a row    → stop re-rolling; park the task with ONE
#                                      message naming the failures and last
#                                      output, instead of retrying again.
# The count is persisted per task per role (core.store bump/reset/get) and a
# delivered result — or a human reply — resets it.
NO_RESULT_SWITCH_AFTER = 2
NO_RESULT_PAUSE_AFTER = 3

# Substrings marking a worker_finished message as a NO-RESULT ending: the run
# ended without delivering a result. A delivered run ("<role> finished") and a
# human/daemon stop are NOT no-result endings and must not feed the ladder.
_NO_RESULT_MARKERS = (
    "ended without reporting",       # core.worker's timeout/crash fallback
    "agent_no_result",               # a run isolated from a broken model/runner
    "failed to start",               # _spawn_worker_safe startup failure
    "vanished without reporting",    # watchdog rescue_stalled (find_abandoned)
    "orphaned by a daemon restart",  # reconcile_on_boot
)


def _is_no_result_ending(text: str) -> bool:
    return any(marker in (text or "") for marker in _NO_RESULT_MARKERS)


def _role_in_text(text: str) -> Optional[str]:
    """The role named in a thread message's text, or None if it carries none.
    Handles "spawning <role>: …" (worker_started), "<role> ended without
    reporting …", "<role> failed to start: …", "<role> queued — …"."""
    t = (text or "").strip()
    if not t:
        return None
    if t.startswith("spawning "):
        parts = t.split()
        return parts[1].rstrip(":.,;") if len(parts) > 1 else None
    words = t.split()
    if not words or words[0] in ("worker", "system", "orchestrator", "human"):
        return None
    if (" ended without reporting" in t or " failed to start" in t
            or " queued " in t):
        return words[0].rstrip(":.,;")
    return None


def _role_of_no_result_ending(thread: list) -> Optional[str]:
    """The role of the thread's latest no-result worker_finished ending. Read
    from the message text when it carries a "<role> …" prefix; the vanished /
    orphaned endings don't, so fall back to the nearest preceding
    worker_started/worker_queued. None when it cannot be told — the caller then
    leaves the counter untouched rather than guess."""
    for m in reversed(thread):
        if m["kind"] == "worker_finished":
            if not _is_no_result_ending(m.get("text") or ""):
                return None          # the latest ending delivered — nothing to escalate
            role = _role_in_text(m["text"])
            if role:
                return role
            continue                 # no role in text — keep looking back
        if m["kind"] in ("worker_started", "worker_queued"):
            return _role_in_text(m["text"]) or None
        if m["kind"] == "result":
            return None              # a delivery before the ending — ambiguous
    return None


def _recount_no_result_streak(task_id: str) -> None:
    """Fold the thread's latest worker_finished into the persisted no-result
    counter: a no-result ending bumps it (per role); any other ending resets it.
    Called on worker_finished passes so every path that closes a run — worker.py's
    timeout fallback, the watchdog's vanished handler, reconcile_on_boot's
    orphans, a startup failure — feeds the SAME counter."""
    thread = store.get_thread(task_id)
    for m in reversed(thread):
        if m["kind"] != "worker_finished":
            continue
        if _is_no_result_ending(m.get("text") or ""):
            role = _role_of_no_result_ending(thread)
            if role:
                store.bump_no_result(task_id, role)
        else:
            store.reset_no_result(task_id)
        return


def _no_result_kind(text: str) -> str:
    if "vanished without reporting" in text:
        return "worker vanished"
    if "orphaned by a daemon restart" in text:
        return "orphaned by a daemon restart"
    if "failed to start" in text:
        return "failed to start"
    if "status=timeout" in text:
        return "timeout"
    if "ended without reporting" in text:
        return "ended without reporting a result"
    if "agent_no_result" in text:
        return "agent_no_result"
    return "no result"


def _recent_no_result_endings(task_id: str, n: int) -> list:
    """The last *n* consecutive no-result endings on the thread, oldest first.
    By construction (bump resets on a different role or a delivery) these are
    the same role's runs — the ones the ladder is escalating."""
    out = []
    for m in reversed(store.get_thread(task_id)):
        if m["kind"] == "worker_finished" and _is_no_result_ending(m.get("text") or ""):
            out.append(m)
            if len(out) >= n:
                break
        elif m["kind"] == "result":
            break
    out.reverse()
    return out


async def _fail_for_repeated_no_results(task_id: str, role: Optional[str], streak: int) -> None:
    """Fail rather than re-roll after repeated no-result endings."""
    lines = [
        f"  #{m['seq']} ({_no_result_kind(m['text'])}) {m['created_at']}: {m['text']}"
        for m in _recent_no_result_endings(task_id, streak)
    ]
    text = (
        f"worker {role or 'this task'} ended without reporting a result "
        f"{streak} times in a row; stopped instead of spending another run.\n\n"
        f"Failed runs:\n" + ("\n".join(lines) if lines else "(none recorded)"))
    store.post_message(task_id, "orchestrator", kind="note", text=text)
    await _terminate(task_id, "failed",
                     reason=f"worker {role or '?'} ended without a result {streak} times in a row")


def _consecutive_worker_failures(task_id: str) -> int:
    """How many of the most recent worker_finished messages, counting back
    from the latest, were crash/timeout fallbacks rather than a real
    finish/approve/request_changes result. A semantic counterpart to
    _consecutive_repeat: the LLM varies its rationale each pass even while
    re-spawning into the same broken runner, so a verbatim-text check alone
    won't catch this — this reads what actually happened, not what the
    orchestrator said about it.

    A human answer resets the chain: the human has looked at the failures
    (fixed the runner, pruned a worktree, ...) and asked to continue — without
    the reset, three stale failures would re-trip the breaker on every reply
    and the task could never be resumed."""
    relevant = [m for m in store.get_thread(task_id) if m["kind"] in ("worker_finished", "answer")]
    n = 0
    for m in reversed(relevant):
        if m["kind"] == "answer":
            break
        if any(marker in m["text"] for marker in _WORKER_FAILURE_MARKERS):
            n += 1
        else:
            break
    return n


SINGLE_AGENT_ATTEMPTS = 2   # one retry: a flaky run is cheap next to a dead task


def _runs_ended_since_human(task_id: str) -> int:
    """How many worker runs have ENDED since the last human answer.

    Counts worker_finished, not the wording of a failure: this is the number of
    times we have actually spent a run, which is what a retry budget is really
    about. A human answer resets it — the human has looked and asked to
    continue, exactly as in _consecutive_worker_failures.
    """
    n = 0
    for m in reversed(store.get_thread(task_id)):
        if m["kind"] == "answer":
            break
        if m["kind"] == "worker_finished":
            n += 1
    return n


def _consecutive_repeat(task_id: str) -> int:
    """How many times in a row the orchestrator posted the EXACT same note.

    Deliberately compares the full "[action] why" text, not just the action —
    spawn_worker repeating with a different role/rationale each time (e.g. an
    engineer/reviewer back-and-forth) is normal progress, not thrash. Only a
    verbatim-identical decision repeating is a genuine stuck loop. Reads the
    thread the orchestrator already writes — no extra schema needed."""
    notes = [m["text"] for m in store.get_thread(task_id) if m["author"] == "orchestrator"]
    if not notes:
        return 0
    last = notes[-1]
    n = 0
    for text in reversed(notes):
        if text == last:
            n += 1
        else:
            break
    return n


def _worker_in_flight(task_id: str) -> bool:
    """True if a worker was spawned and hasn't reported back yet — i.e. the
    most recent worker_started has no worker_finished after it. Used to stop a
    mid-run event (e.g. a human reply) from spawning a SECOND worker for the
    same task; the running worker's completion drives the next decision, which
    will see whatever was posted in the meantime."""
    thread = store.get_thread(task_id)
    last_start = None
    for i, m in enumerate(thread):
        if m["kind"] in ("worker_started", "worker_queued"):
            last_start = i
    if last_start is None:
        return False
    return not any(m["kind"] == "worker_finished" for m in thread[last_start + 1:])


def _reviewer_approved(task_id: str) -> bool:
    """True once a reviewer has posted an APPROVED result on the thread. The
    orchestrator never self-certifies quality (see the system prompt), so
    'done' is gated on this. The verdict must lead the text (normalized for
    case/whitespace) and must not be negated ("NOT APPROVED")."""
    def _is_approved(text: str) -> bool:
        t = (text or "").lstrip().upper()
        return t.startswith("APPROVED") and not t.startswith("NOT APPROVED")

    if any(m["author"] == "reviewer" and m["kind"] == "result" and _is_approved(m["text"])
           for m in store.get_thread(task_id)):
        return True
    # An approval from the branch's own independent review counts too — it is
    # the stricter of the two (it answers to the recorded check).
    return _mr_review(task_id)["verdict"] == "approved"


def _reviewer_changes_unaddressed(thread: list) -> bool:
    """True when a reviewer asked for changes and no engineer has run since —
    i.e. the obvious-step rule would queue the engineer. Used by both that rule
    (case c) and the `_mr_review running` guard in handle_event.

    A CHANGES REQUESTED verdict already on the thread is actionable NOW, so the
    guard must let the pass through and queue the engineer in the same pass
    instead of waiting for the branch's own independent review to finish
    (task-788f0e41: the reviewer's result and worker_finished sat for 30 minutes
    while the independent review ran, because every pass hit the guard). Once the
    engineer has run since the verdict there is nothing left to do mechanically —
    the guard may resume its noop so a continue cannot loop through the model.

    The reviewer's own result is the primary signal; the independent review's
    verdict note ("review verdict for mr-…") is consulted only when no result is
    on the thread. A note that lands after the result already spawned the
    engineer is therefore ignored — the result is found first and the note stays
    harmless.
    """
    # Primary: a reviewer result on this thread ("CHANGES REQUESTED: …").
    idx = -1
    for i in reversed(range(len(thread))):
        m = thread[i]
        if m["kind"] == "result" and "review" in (m["author"] or "").lower():
            t = (m["text"] or "").lstrip().upper()
            if t.startswith("CHANGES REQUESTED"):
                idx = i
                break
    # Fallback: the independent review task's verdict note, for tasks that only
    # mr-reviewer reviewed (it posts a note, not a result, on this thread).
    if idx < 0:
        import re
        _VERDICT_NOTE = re.compile(r"^review verdict for (mr-\S+?):\s*CHANGES REQUESTED", re.I)
        for i in reversed(range(len(thread))):
            m = thread[i]
            if m["kind"] == "note" and m["author"] == "system":
                if _VERDICT_NOTE.match(m["text"] or ""):
                    idx = i
                    break
    if idx < 0:
        return False

    # Already addressed? An engineer that ran after the verdict counts.
    for m in thread[idx + 1:]:
        if m["kind"] in ("worker_started", "worker_queued", "worker_finished"):
            if "engineer" in (m["text"] or "").lower():
                return False
    return True


def _is_changes_requested(m: dict) -> bool:
    """True for a CHANGES REQUESTED verdict on the thread — either a reviewer's
    own result ("CHANGES REQUESTED: …") or the independent review's verdict note
    ("review verdict for mr-…: CHANGES REQUESTED — …")."""
    if m["kind"] == "result" and "review" in (m["author"] or "").lower():
        if (m["text"] or "").lstrip().upper().startswith("CHANGES REQUESTED"):
            return True
    if m["kind"] == "note" and m["author"] == "system":
        import re
        if re.match(r"^review verdict for (mr-\S+?):\s*CHANGES REQUESTED",
                    m["text"] or "", re.I):
            return True
    return False


def _unanswered_changes_requested(thread: list) -> bool:
    """True when a CHANGES REQUESTED verdict on the CURRENT head is unanswered.

    The conflicting-verdict rule: an unanswered CHANGES REQUESTED blocks done,
    whichever reviewer wrote it — the embedded task reviewer's result or the
    independent review's verdict note — and APPROVED counts only when no
    reviewer requested changes on that head (task-df5a3fcc: a task reviewer's
    CHANGES REQUESTED was overwritten on the MR row by an mr-reviewer APPROVED,
    and the pass marked done on a head the first reviewer had rejected).

    "Answered" means a newer head. The thread tracks heads as commit messages,
    so a commit after the request is proof the engineer addressed it; without
    one, the request still stands against the head the reviewers saw.
    """
    idx = -1
    for i in reversed(range(len(thread))):
        if _is_changes_requested(thread[i]):
            idx = i
            break
    if idx < 0:
        return False
    for m in thread[idx + 1:]:
        if m["kind"] == "commit":
            return False
    return True


def _mr_review(task_id: str) -> dict:
    """What the INDEPENDENT review of this task's branch says.

    Every opened MR gets its own review task (core.reviews.ensure_review_task),
    run by mr-reviewer against the daemon's own recorded check. The orchestrator
    used to read none of that: it looked only for a reviewer result on its own
    thread, so it spawned a second reviewer beside the first. Both read the same
    branch, and the second one — having no record of the check in its prompt —
    re-ran the whole suite. On task-20504ac8 that was four minutes of duplicated
    work, most of it after the branch had already been merged.

    Returns {verdict, running}: the verdict recorded on the MR row, and whether
    a review task for it is still on its feet.
    """
    from . import mergerequests, reviews
    mr = mergerequests.latest_for_task(task_id)
    if not mr:
        return {"verdict": "", "running": False}
    verdict = (mr.get("review_status") or "").strip()
    # A verdict about a commit the branch has moved past says nothing about the
    # branch as it stands — the new head needs its own review.
    if mergerequests.stale_review(mr):
        verdict = ""
    running = any(
        t["status"] in ("active", "waiting", "paused")
        and t.get("agent") == "mr-reviewer"
        and (reviews.parse_review_marker(t.get("goal") or "") or {}).get("mr_id") == mr["id"]
        for t in store.list_tasks()
    )
    return {"verdict": verdict, "running": running}


def _produced_something(task_id: str) -> bool:
    """Did this task change anything? A reviewer certifies work; a task that
    only investigated and answered has nothing for one to read, and sending it
    through a review made a question take a delivery cycle to answer."""
    return any(m["kind"] in ("commit", "mr") for m in store.get_thread(task_id))


def _children_pending(task_id: str) -> bool:
    """True if this task fanned out and at least one child is still running.
    The parent waits (noop) until every child is terminal — the child_finished
    events wake it, so it never polls."""
    kids = store.list_children(task_id)
    return bool(kids) and any(c["status"] not in ("done", "failed") for c in kids)


def _all_children_done(task_id: str) -> bool:
    """True if this task fanned out and every child succeeded. A coordinator
    task produces no code, so this — not a reviewer — gates its 'done'."""
    kids = store.list_children(task_id)
    return bool(kids) and all(c["status"] == "done" for c in kids)


async def _terminate(task_id: str, status: str, reason: str = "") -> None:
    """Set a terminal status AND reclaim the task's disk (worktrees, bare
    clones, run logs). Best-effort cleanup — never let it block termination."""
    task = store.get_task(task_id)
    store.set_status(task_id, status, cause=reason or None)
    # Nothing this task's workers are still doing can change the outcome now.
    # A live case: a reviewer kept running for four minutes after its branch had
    # been reviewed and merged, re-running the whole test suite, because the
    # only thing that ever stopped a worker was a human pressing Stop.
    from . import cancellation
    stopped = cancellation.request(task_id, why=f"the task is {status}")
    if stopped:
        store.post_message(task_id, "system", kind="note",
                           text=f"stopped {stopped} worker(s) still running — the task is {status}")
    if status == "failed":
        # Every failed transition passes through here — the one choke point.
        # 8 of this daemon's 9 historical failures were silent; not anymore.
        notify.send("task_failed", task_id=task_id,
                    title=store.task_display_title(task) if task else task_id,
                    reason=reason)
    try:
        from .worker import cleanup_task
        cleanup_task(task_id)
    except Exception:
        logger.exception("cleanup failed for task %s", task_id)

    # Roll up to a fan-out parent: a finishing child notifies its parent's
    # thread and wakes it, exactly as a worker posts worker_finished and wakes
    # its task. The parent's next pass re-reads the thread and re-decides.
    if task and task.get("parent_id"):
        store.post_message(
            task["parent_id"], "system", kind="child_finished",
            text=f"[{status}] child '{task['goal']}' ({task['repo'] or 'no repo'})",
        )
        emit(task["parent_id"], "child_finished")


async def _fail_on_error(task_id: str, exc: Exception = None) -> None:
    """Fail an active task after an unexpected pass error instead of parking it
    behind a human reply; the daemon is unattended."""
    task = store.get_task(task_id)
    if not task or task["status"] in ("done", "failed"):
        return
    reason = f"internal error interrupted a pass: {exc}" if exc else "internal error interrupted a pass"
    store.post_message(task_id, "orchestrator", kind="note", text=f"[error] {reason}")
    await _terminate(task_id, "failed", reason=reason)


DecideFn = Callable[[dict, str], Awaitable[Decision]]


def _check_failed(task: dict, thread: list) -> Optional[Decision]:
    """Deterministically handle a failed daemon check: one engineer retry on
    this head, then fail instead of looping through model/review calls."""
    from . import mergerequests
    mr = mergerequests.latest_for_task(task["id"])
    if not mr or (mr.get("check_status") or "").strip() != "failed":
        return None
    head = (mr.get("check_head") or "").strip()
    current = mergerequests.current_head(mr)
    if head and current and head != current:
        return None
    short = head[:8] or "current head"
    marker = f"failing check on {short}"
    output = (mr.get("check_output") or "").strip()[-3000:]
    if any(m["kind"] == "worker_started" and marker in (m.get("text") or "")
           for m in thread):
        return Decision(action="fail",
                        reason=(f"the daemon's check failed on {short} after an "
                                f"engineer retry: {output[-500:]}"),
                        why="rule: check still failing")
    return Decision(
        action="spawn_worker", role="engineer",
        instruction=(f"Fix the {marker}. Run the configured check, correct the code "
                     "or tests it reports, commit, and update the merge request with "
                     "open_mr. Do not change the check command or delete/skip "
                     f"unrelated tests.\n\nCheck output:\n{output}"),
        why=f"rule: check failed on {short}")


def _obvious_step(task: dict, thread: list) -> Optional[Decision]:
    """Return a decision for unambiguous thread states, or None to ask the model.

    These are mechanical decisions based on latest message state, not requiring
    the orchestrator agent: review is needed after an engineer delivers an MR,
    done when a reviewer approves and the check passes, and re-engineer when
    a reviewer requests changes. Never decides if a human message arrived after
    the last worker result, or if the task has children or a pinned agent."""
    from .config import get_config
    from . import mergerequests

    # Feature flag: rules can be turned off entirely.
    if not get_config("orchestrator.rules", True):
        return None

    # Never decide on a task with a pinned agent or with children.
    if task.get("agent") or store.list_children(task["id"]):
        return None

    # Never decide if a human answer or external message arrived after the last
    # worker result — the model must read those.
    def _last_worker_result_idx() -> int:
        """Index of the last result from a worker, or -1 if none."""
        for i in reversed(range(len(thread))):
            if thread[i]["kind"] == "result" and thread[i]["author"] != "orchestrator":
                return i
        return -1

    def _has_later_human_or_external(start_idx: int) -> bool:
        """True if a human answer or external message comes after start_idx."""
        for m in thread[start_idx + 1:]:
            if m["author"] == "human" or m["kind"] in ("answer", "external"):
                return True
        return False

    last_result_idx = _last_worker_result_idx()
    if last_result_idx >= 0 and _has_later_human_or_external(last_result_idx):
        return None

    # Case a: engineer delivered an MR, or committed without opening one.
    def _check_engineer_result_needs_review() -> Optional[Decision]:
        engineer_result_idx = next((i for i in reversed(range(len(thread)))
            if thread[i]["kind"] == "result"
            and thread[i]["author"] != "orchestrator"
            and "review" not in (thread[i]["author"] or "").lower()
            and thread[i]["author"] != "qa"), -1)
        if engineer_result_idx < 0:
            return None
        if any(m["kind"] == "result" and "review" in (m["author"] or "").lower()
               for m in thread[engineer_result_idx + 1:]):
            return None

        mr = mergerequests.latest_for_task(task["id"])
        if not mr:
            if any(m["kind"] == "commit" for m in thread):
                return Decision(
                    action="spawn_worker", role="engineer",
                    instruction=("Your commits are on the branch but no merge request was opened. "
                                 "Open it with open_mr now; do not change the code."),
                    why="rule: committed work has no merge request")
            return None

        review = _mr_review(task["id"])
        if review["running"] or review["verdict"] in ("pending", "approved", "changes_requested"):
            return None
        return Decision(
            action="spawn_worker", role="reviewer",
            instruction=(f"Verify the task goal is fully met: {task['goal']}. "
                         "Start your final result with the single word APPROVED "
                         "or with CHANGES REQUESTED."),
            why="rule: engineer delivered an MR; review is next")

    # Case b: reviewer approved and the MR check passed.
    def _check_reviewer_approved() -> Optional[Decision]:
        """Mark done when a reviewer approved and the MR is delivered, with no
        newer engineer commit.

        Two rules harden this against lost work:
        (1) an unanswered CHANGES REQUESTED on the current head blocks done
        no matter which reviewer wrote it — APPROVED counts only when no
        reviewer requested changes on that head;
        (2) in an auto-merge repo, done means the MR is actually MERGED — a
        merge auto-merge reports it cannot deliver is the engineer's next, not
        done.
        """
        # Rule 1: an unanswered CHANGES REQUESTED on the current head blocks
        # done — the engineer addresses it next (case c), never done.
        if _unanswered_changes_requested(thread):
            return None

        # The last approval on the thread: a reviewer's own result, or the
        # system note that carries the branch's independent review verdict
        # ("review verdict for mr-…: APPROVED"), which _reviewer_approved
        # already counts as an approval.
        reviewer_approval_idx = -1
        for i in reversed(range(len(thread))):
            m = thread[i]
            t = (m["text"] or "").lstrip().upper()
            is_reviewer = m["kind"] == "result" and "review" in (m["author"] or "").lower()
            is_verdict = (m["kind"] == "note" and m["author"] == "system"
                          and t.startswith("REVIEW VERDICT FOR") and ": APPROVED" in t)
            if (is_reviewer and t.startswith("APPROVED") and not t.startswith("NOT APPROVED")) \
                    or is_verdict:
                reviewer_approval_idx = i
                break
        if reviewer_approval_idx >= 0 and not _reviewer_approved(task["id"]):
            return None

        if reviewer_approval_idx < 0:
            return None

        # Check that the MR's check passed (merge_block_reason is None).
        mr = mergerequests.latest_for_task(task["id"])
        if not mr:
            return None

        # Rule 2: with auto_merge on, done means the MR is actually MERGED, and
        # anything auto-merge cannot deliver — a conflict, a failing check, a
        # verdict stale against the current head — is the engineer's next, with
        # that reason in its instruction, not done.
        if mergerequests.auto_merge_on(mr):
            if mr.get("status") != "merged":
                block = mergerequests.auto_merge_block_reason(mr)
                if block is not None:
                    target = mr.get("target_branch") or "main"
                    short = (mergerequests.current_head(mr) or mr.get("check_head") or "current")[:8]
                    marker = f"resolve auto-merge block on {short}"
                    if any(m["kind"] == "worker_started" and marker in (m.get("text") or "")
                           for m in thread):
                        return Decision(action="fail",
                                        reason=(f"auto-merge remained blocked after an engineer "
                                                f"retry on {short}: {block}"),
                                        why="rule: auto-merge still blocked")
                    return Decision(
                        action="spawn_worker", role="engineer",
                        instruction=(f"{marker}. The MR is approved and the check passed, but "
                                     f"auto-merge cannot deliver it: {block}. Run `git merge {target}` "
                                     "in your checkout, resolve any conflicts, commit, and update "
                                     "the merge request with open_mr."),
                        why="rule: auto-merge is blocked")
                return None  # the sweep will land it — not done until it is merged

        if mergerequests.merge_block_reason(mr) is not None:
            return None  # check hasn't passed

        # Check that no commit messages come after the reviewer approval.
        for m in thread[reviewer_approval_idx + 1:]:
            if m["kind"] == "commit":
                return None  # newer engineer commit exists

        # A device check that did not pass, with no commit after it, is not done;
        # in a repo that wants device checks, no PASS on the last commit is not done.
        qa_idx, qa_verdict = _latest_qa_verdict(thread)
        if qa_idx >= 0 and qa_verdict != "PASS" \
                and not any(m["kind"] == "commit" for m in thread[qa_idx + 1:]):
            return None
        if _repo_qa_platform(task):
            last_commit = max((i for i, m in enumerate(thread) if m["kind"] == "commit"), default=-1)
            if qa_idx < last_commit or qa_verdict != "PASS":
                return None

        return Decision(action="done", why="rule: reviewer approved and the check passed")

    # Case c: reviewer requested changes, no engineer since.
    def _check_reviewer_requested_changes() -> Optional[Decision]:
        """Spawn engineer when reviewer requests changes and no engineer has run since."""
        if not _reviewer_changes_unaddressed(thread):
            return None
        limit = int(get_config("max_review_loops", 3) or 3)
        if sum(1 for m in thread if _is_changes_requested(m)) >= limit:
            return Decision(action="fail",
                            reason=f"review loop limit reached ({limit} rounds)",
                            why="rule: review loop bounded")
        return Decision(
            action="spawn_worker", role="engineer",
            instruction="Address the reviewer's requested changes on this branch (see the latest reviewer result in the thread), commit, and update the merge request with open_mr.",
            why="rule: reviewer requested changes"
        )

    # Case q0: a repo that asks for a device check (repos[].qa: android|ios)
    # gets one on every delivered change, before the review: the deterministic
    # "engineer delivered an MR → reviewer" rule below would otherwise always
    # win, and qa would never run.
    def _check_qa_needed() -> Optional[Decision]:
        platform = _repo_qa_platform(task)
        if not platform or not mergerequests.latest_for_task(task["id"]):
            return None
        last_commit = max((i for i, m in enumerate(thread) if m["kind"] == "commit"), default=-1)
        if last_commit < 0:
            return None
        if any(m["kind"] == "result" and m["author"] == "qa" for m in thread[last_commit + 1:]):
            return None
        if not any(m["kind"] == "result" and m["author"] not in ("qa", "orchestrator")
                   and "review" not in (m["author"] or "").lower() for m in thread[last_commit + 1:]):
            return None  # the engineer has not reported on this commit yet
        return Decision(
            action="spawn_worker", role="qa", device=platform,
            instruction=(f"Check this change on a device: {task['goal']}\n\nBuild and install "
                         "the app from this branch, drive it to the screen the goal is about, "
                         "and reproduce the scenario it describes. Verdict first: PASS only if "
                         "the reported behaviour is right in that scenario."),
            why="rule: the repo wants a device check before review")

    # Case q: a device check (qa) is the last word on a change a person would
    # see. Tests and an approval were all green on ABC-25944 while the symptom
    # was still on the device — only qa saw it. So a FAIL goes back to the
    # engineer with qa's findings, and it blocks done until a new commit exists.
    def _check_qa_failed() -> Optional[Decision]:
        idx, verdict = _latest_qa_verdict(thread)
        if idx < 0 or verdict != "FAIL":
            return None
        if any(m["kind"] == "commit" for m in thread[idx + 1:]):
            return None  # the engineer already answered it; the next qa run decides
        return Decision(
            action="spawn_worker", role="engineer",
            instruction=("The on-device check (qa) FAILED — the symptom is still there on the "
                         "device. Read qa's latest result in the thread (its steps and "
                         "screenshots) and fix the cause it observed, not the one assumed "
                         "before. Add a test that fails on the current branch for that cause, "
                         "commit, and update the merge request with open_mr.\n\n"
                         "qa's result:\n" + (thread[idx]["text"] or "")[:3000]),
            why="rule: qa failed on the device")

    result = _check_qa_failed()
    if result:
        return result

    result = _check_qa_needed()
    if result:
        return result

    # Try the three cases in order.
    result = _check_engineer_result_needs_review()
    if result:
        return result

    result = _check_reviewer_approved()
    if result:
        return result

    result = _check_reviewer_requested_changes()
    if result:
        return result

    return None


QA_VERDICTS = ("NOT REPRODUCED", "INCONCLUSIVE", "REPRODUCED", "PASS", "FAIL")


def _repo_qa_platform(task: dict) -> str:
    """"android" / "ios" when the task's repo asks for a device check on every
    change (config.yaml repos[].qa), else ""."""
    from .repos import get_repo
    value = ((get_repo(task.get("repo") or "") or {}).get("qa") or "").strip().lower()
    return value if value in ("android", "ios") else ""


def _latest_qa_verdict(thread: list) -> tuple:
    """(index, verdict) of qa's latest result — verdict is the first word(s) of
    its first line, one of QA_VERDICTS, or "" when it starts with none; (-1, "")
    when qa never reported."""
    for i in reversed(range(len(thread))):
        m = thread[i]
        if m["kind"] == "result" and m["author"] == "qa":
            head = (m["text"] or "").lstrip().upper()
            return i, next((v for v in QA_VERDICTS if head.startswith(v)), "")
    return -1, ""


async def handle_event(
    task_id: str, event_type: str, decide_fn: Optional[DecideFn] = None,
) -> tuple:
    """One cold pass. Returns (decision, background_task_or_None) — the task
    is only non-None for spawn_worker, exposed so tests can await it."""
    task = store.get_task(task_id)
    # One statement of "may the loop act on this" (see pass_blocked_by): a
    # running worker must not get a second one spawned behind it, and a parent
    # mid-fan-out waits for its children's child_finished roll-ups. Not
    # spontaneous — an event brought us here, so a parked `waiting` task is
    # allowed to proceed; that is how a human reply resumes it.
    blocked = pass_blocked_by(task, spontaneous=False, event_type=event_type)
    if blocked:
        decision = Decision(action="noop", why=blocked)
        # For a continue event that finds nothing to do, post an explanatory note,
        # but dedupe it so we don't spam identical messages every watchdog cycle.
        if event_type == "continue":
            thread = store.get_thread(task_id) if task else []
            decision_text = f"[{decision.action}] {decision.why}"
            should_post = True
            if thread:
                last_msg = thread[-1]
                if (last_msg["author"] == "orchestrator" and
                    last_msg["kind"] == "note" and
                    last_msg["text"] == decision_text):
                    should_post = False
            if should_post:
                store.post_message(task_id, "orchestrator", kind="note", text=decision_text)
        return decision, None

    # Budget guard: stop spending on a task (or for the day) once a configured
    # cap is hit — park it as waiting so a human decides. A human reply bypasses
    # the check for that one pass, so replying means "continue".
    if event_type != "human_replied":
        over = _budget_exceeded(task_id)
        if over:
            if over.startswith("daily budget"):
                pause(task_id, "budget", f"[budget] {over}")
                return Decision(action="noop", why="budget guard"), None
            await _terminate(task_id, "failed", reason=over)
            return Decision(action="fail", reason=over, why="budget guard"), None

    # Single-agent mode: a task with a pinned agent skips the orchestrator
    # entirely — that one agent handles it solo, and its result completes the
    # task (no dispatch, no reviewer).
    if task.get("agent"):
        return await _handle_single_agent(task)

    if _pass_count(task_id) >= MAX_PASSES:
        store.post_message(task_id, "orchestrator", kind="note",
                           text="[fail] pass budget exceeded — stopping to avoid runaway cost")
        await _terminate(task_id, "failed", reason="pass budget exceeded — stopped to avoid runaway cost")
        return Decision(action="fail", reason="pass budget exceeded", why="budget"), None

    from .config import get_config
    max_runs = int(get_config("max_worker_runs_per_task", DEFAULT_MAX_WORKER_RUNS) or 0)
    if max_runs and sum(1 for m in store.get_thread(task_id)
                        if m["kind"] == "worker_started") >= max_runs:
        reason = f"worker run budget exceeded ({max_runs} runs) — stopping to avoid runaway cost"
        store.post_message(task_id, "orchestrator", kind="note", text=f"[fail] {reason}")
        await _terminate(task_id, "failed", reason=reason)
        return Decision(action="fail", reason=reason, why="worker run budget"), None

    # No-result escalation ladder: a role whose runs keep ending without a
    # result switches runner after NO_RESULT_SWITCH_AFTER and fails the task
    # after NO_RESULT_PAUSE_AFTER (no human wait).
    if event_type == "worker_finished":
        _recount_no_result_streak(task_id)
    streak_role, streak = store.get_no_result_streak(task_id)
    if streak >= NO_RESULT_PAUSE_AFTER:
        await _fail_for_repeated_no_results(task_id, streak_role, streak)
        return Decision(action="fail",
                        reason=f"worker {streak_role} kept ending without a result",
                        why="repeated no-result endings"), None

    # Someone else is already reviewing this task's branch: wait for that
    # verdict instead of paying for a pass that can only decide to wait — or,
    # worse, spawning a reviewer beside it. The verdict emits its own event.
    # Except when a CHANGES REQUESTED verdict is already on the thread and the
    # engineer has not run since: that is actionable now, and waiting would
    # swallow it until the independent review happens to finish (task-788f0e41:
    # 30 minutes of dead time). Let those passes through to the rules. A merged
    # MR is settled too: its late review task must not hold the origin task
    # active forever after the merge event already arrived.
    from . import mergerequests
    latest_mr = mergerequests.latest_for_task(task_id)
    branch_still_open = latest_mr is None or latest_mr.get("status") == "open"
    if (event_type != "human_replied"
            and branch_still_open
            and _mr_review(task_id)["running"]
            and not _worker_in_flight(task_id)
            and not _reviewer_changes_unaddressed(store.get_thread(task_id))):
        decision = Decision(action="noop", why="the branch's own review is still running")
        if event_type == "continue":
            thread = store.get_thread(task_id)
            decision_text = f"[{decision.action}] {decision.why}"
            should_post = True
            if thread:
                last_msg = thread[-1]
                if (last_msg["author"] == "orchestrator" and
                    last_msg["kind"] == "note" and
                    last_msg["text"] == decision_text):
                    should_post = False
            if should_post:
                store.post_message(task_id, "orchestrator", kind="note", text=decision_text)
        return decision, None

    thread = store.get_thread(task_id)
    thread_text = store.render_thread(task_id, for_prompt=True)

    # Deterministic rules first: failed check, then obvious thread states.
    decision = _check_failed(task, thread) or _obvious_step(task, thread)
    if decision is None:
        # No obvious rule matched; ask the model.
        decide = decide_fn or _decide
        decision = await decide(task, thread_text)

    # The orchestrator must not self-certify quality — a 'done' needs a
    # reviewer's approval on the thread. Otherwise, spawn one.
    # An answer is only a deliverable when nothing was built. A task that
    # committed or opened a merge request goes through review like any other —
    # answering instead would be a way around the gate.
    if decision.action == "answer" and _produced_something(task_id):
        decision = Decision(action="done", why=decision.why or "the work is delivered, not merely answered")

    # Committed work is not done until it is on a merge request: the commit
    # lives only on the task branch, and a 'done' hands the task to cleanup,
    # which deletes that branch's clone when no MR is open — losing the work
    # (SIS-114: an approved, committed task with no MR went done and cleanup
    # deleted the only copy of the commits). Send it back to the engineer to
    # open the MR. A task whose deliverable is an answer or a doc commits
    # nothing, so this never blocks those.
    from . import mergerequests
    if (decision.action == "done"
            and any(m["kind"] == "commit" for m in store.get_thread(task_id))
            and mergerequests.latest_for_task(task_id) is None):
        decision = Decision(
            action="spawn_worker", role="engineer",
            instruction=("Your commits are on the branch but no merge request was opened. "
                         "Open it with open_mr now; do not change the code."),
            why="committed work has no merge request",
        )
    elif decision.action == "done" and not (_reviewer_approved(task_id) or _all_children_done(task_id)):
        decision = Decision(
            action="spawn_worker", role="reviewer",
            instruction=(f"Verify the task goal is fully met: {task['goal']}. "
                         "Start your final result with the single word APPROVED "
                         "or with CHANGES REQUESTED."),
            why="a reviewer must approve before done",
        )

    store.post_message(task_id, "orchestrator", kind="note", text=f"[{decision.action}] {decision.why}")

    if decision.why != LIMIT_WAIT_WHY and _consecutive_repeat(task_id) > MAX_CONSECUTIVE_REPEATS:
        store.post_message(
            task_id, "orchestrator", kind="note",
            text=f"[fail] circuit breaker — {decision.action!r} repeated too many times",
        )
        await _terminate(task_id, "failed",
                         reason=f"circuit breaker — {decision.action!r} repeated too many times")
        return Decision(action="fail", reason="circuit breaker tripped", why="thrash"), None

    bg_task = await _execute(task_id, decision)

    # A pure think/no-op leaves the task active with nothing to wake it — re-emit
    # so the loop takes another pass. Identical repeats trip the thrash breaker;
    # the pass budget bounds a wandering one. Either way, never a silent stall.
    if decision.action in ("note", "noop"):
        cur = store.get_task(task_id)
        if cur and cur["status"] == "active":
            emit(task_id, "continue")

    return decision, bg_task


async def _handle_single_agent(task: dict) -> tuple:
    """Drive a task pinned to one agent, with no orchestrator in the loop:
    spawn the agent once; when it reports back, its result completes the task.
    No dispatch and no reviewer — but a run that ends with nothing to show is
    retried once (SINGLE_AGENT_ATTEMPTS) before the task is failed."""
    task_id = task["id"]
    thread = store.get_thread(task_id)

    from .worker import was_stopped_by_a_human

    # A run that a human stopped produced no result, but that is not the same as
    # having nothing to show — the work was interrupted mid-instruction. Failing
    # it here made a stopped pinned task permanently unresumable: replying
    # re-entered this branch and failed it again. Re-run instead; the worker
    # sees the whole thread, so the human's new instruction comes with it.
    stopped = was_stopped_by_a_human(thread)
    if stopped:
        store.set_status(task_id, "active")
        bg = _start_worker(task_id, task["agent"], task["goal"], task.get("repo"))
        return Decision(
            action="spawn_worker", role=task["agent"],
            why=f"single-agent task — re-running {task['agent']} after a human stop"), bg

    # A reported result (finish/approve) → done.
    if any(m["kind"] == "result" for m in thread):
        store.post_message(task_id, "orchestrator", kind="note",
                           text=f"[done] {task['agent']} completed the task")
        await _terminate(task_id, "done")
        return Decision(action="done", why="pinned agent completed"), None

    # Nothing to show — either the agent has not run yet, or it ran and reported
    # nothing. Both are answered by spending a run, and both are bounded by the
    # same budget: the number of runs already ended (plus the task budget guard
    # above), so a broken runner still stops instead of respawning forever.
    #
    # The half that changed: a run that ended empty used to fail the task on the
    # spot, and six of the seven failures in the ledger died exactly there — an
    # mr-reviewer that hit its idle timeout or never called its finishing tool,
    # on a review that then never happened until a human noticed. A silent
    # subprocess is not a verdict about the work. The retry re-reads the whole
    # thread, so the second attempt starts knowing how the first one died.
    runs = _runs_ended_since_human(task_id)
    if runs < SINGLE_AGENT_ATTEMPTS:
        store.set_status(task_id, "active")
        bg = _start_worker(task_id, task["agent"], task["goal"], task.get("repo"))
        if runs:
            why = (f"{task['agent']} ended without a result — retrying "
                   f"(attempt {runs + 1} of {SINGLE_AGENT_ATTEMPTS})")
            store.post_message(task_id, "orchestrator", kind="note", text=f"[retry] {why}")
        else:
            why = f"single-agent task — running {task['agent']}"
        return Decision(action="spawn_worker", role=task["agent"], why=why), bg

    store.post_message(
        task_id, "orchestrator", kind="note",
        text=(f"[fail] {task['agent']} ended without a result "
              f"({runs} attempt{'' if runs == 1 else 's'})"))
    try:
        from .reviews import record_review_death
        record_review_death(
            task.get("goal", ""),
            reason=f"ended without a result ({runs} attempt{'' if runs == 1 else 's'})",
        )
    except Exception:  # noqa: BLE001 — a bookkeeping error must not stop the fail
        logger.exception("could not record review death for task %s", task_id)
    await _terminate(task_id, "failed", reason="pinned agent produced no result")
    return Decision(action="fail", reason="pinned agent produced no result",
                    why="single-agent failure"), None


_PAUSE_NOTES = {
    "closed": "It resumes on its own when Sisyphus opens again.",
    "limits": "It resumes on its own once a window resets.",
    "budget": "It resumes on its own when the budget resets.",
    "stopped": "Press Resume (or reply) to continue.",
}


def pause(task_id: str, kind: str, reason: str) -> None:
    """Interrupt a task without asking anyone anything (store.PAUSE_KINDS
    says what resumes each kind). Not `waiting`: that is a question for a
    human, and a paused task on the Wants-you surface got answered with
    "Huh?" — twice, which resumed it twice."""
    store.set_status(task_id, "paused", cause=reason, pause_kind=kind)
    store.post_message(task_id, "system", kind="note",
                       text=f"paused — {reason}. {_PAUSE_NOTES[kind]}")


def resume(task_id: str, why: str) -> bool:
    """Put a paused task back to work. False if it was not paused — a second
    Resume, or one racing an automatic resume, is a no-op rather than a
    second worker."""
    task = store.get_task(task_id)
    if not task or task["status"] != "paused":
        return False
    store.set_status(task_id, "active", cause=why)
    store.post_message(task_id, "system", kind="note", text=f"resumed — {why}")
    emit(task_id, "continue")
    return True


def _park_for_limits(task_id: str, agent_name: str, reason: str) -> None:
    """Hold a task whose agent has no usable runner until a subscription
    window resets; core.limits.poll_forever resumes it."""
    from . import limits
    limits.park(task_id, agent_name)
    pause(task_id, "limits", f"[limits] {reason}")


# Tasks whose worker is queued behind the concurrency gate right now. It has no
# session yet — it has not started — so to find_abandoned it looked exactly like
# a worker that died: after ten quiet minutes the watchdog closed its marker, the
# orchestrator queued another, and when a slot freed BOTH ran (SIS-83: six
# "vanished" in one afternoon while two slots were busy). In memory on purpose:
# after a restart nothing is queued, and reconcile_on_boot handles the markers.
_AWAITING_SLOT: dict = {}


def _release_slot_wait(task_id: str) -> None:
    n = _AWAITING_SLOT.get(task_id, 0) - 1
    if n > 0:
        _AWAITING_SLOT[task_id] = n
    else:
        _AWAITING_SLOT.pop(task_id, None)


def _worker_already_live_or_queued(task_id: str) -> str:
    """A description of a worker already live or queued for *task_id*, or ""
    if the task has none.

    The spawn choke point runs this so a reply or resume can never start a
    second worker for the same task (task-cf2a500f, task-09b4492e: two
    engineers mutated one worktree). The thread markers alone are not enough —
    a worker_queued marker followed by an *older* worker_finished makes
    _worker_in_flight read False while a worker is genuinely queued or live —
    so the queued and live registries are checked first.
    """
    if task_id in _AWAITING_SLOT:
        return "a worker is already queued for a slot"
    from . import sessions
    live = [s for s in sessions.list_for_task(task_id) if s.get("kind") == "worker"]
    if live:
        return f"worker {live[0].get('role') or 'worker'} is already live"
    if _worker_in_flight(task_id):
        return "a worker is already in flight"
    return ""


def _queue_worker(task_id: str, role: str) -> bool:
    """Mark a worker as queued — synchronously, before anything awaits — or
    pause the task if the worker has no runner to go to. Returns whether to go
    on and run it.

    Synchronous on purpose. Posted from inside the spawned coroutine, the
    marker landed only after the event loop got round to it, and two human
    replies a few seconds apart each drove a pass that saw "no worker in
    flight" and started one: two engineers on one worktree (task-cf2a500f).

    Idempotent per task: every spawn — queue and start alike — passes through
    here, so a spawn request for a task that already has a live or queued
    worker is dropped, with a note on the thread saying why.

    The no-result escalation ladder acts here: once a role's runs have ended
    without a result NO_RESULT_SWITCH_AFTER times in a row, the runner choice
    skips the first usable option — the one that failed — for the next option
    in the role's model class. When the class has no second option (or the
    choice is a pin, which cannot move), it says so on the thread and continues
    on the same runner; the next failure then crosses the pause threshold.
    """
    from . import agents, model_classes
    # Never run (or queue) two workers on one task. A reply or resume arriving
    # while a worker is live or queued must not create a second worker — or a
    # second queue entry behind _AWAITING_SLOT.
    existing = _worker_already_live_or_queued(task_id)
    if existing:
        store.post_message(task_id, "orchestrator", kind="note",
                           text=f"[spawn_worker] dropped: {existing}; not starting a second worker")
        return False
    # A run with no runner is not a run: it must not spend one of a pinned
    # task's attempts or look like a worker in flight.
    streak_role, streak = store.get_no_result_streak(task_id)
    want_switch = streak_role == role and streak >= NO_RESULT_SWITCH_AFTER
    choice = model_classes.choose(role, skip=1 if want_switch else 0)
    if choice.runner is None:
        if want_switch:
            first = model_classes.choose(role)
            if first.runner is not None:
                store.post_message(
                    task_id, "orchestrator", kind="note",
                    text=(f"[spawn_worker] {role} ended without a result {streak} times "
                          "in a row but has no alternative runner (no second runner in "
                          "its model class) — retrying on the same one"))
                choice = first
        if choice.runner is None:
            cls = model_classes.class_of(agents.get_agent(role) or {})
            _park_for_limits(task_id, role, choice.why_none(cls))
            return False
    elif want_switch:
        if choice.source in ("pin", "default"):
            store.post_message(
                task_id, "orchestrator", kind="note",
                text=(f"[spawn_worker] {role} ended without a result {streak} times in a "
                      "row but has no alternative runner — retrying on the same one"))
        else:
            store.post_message(
                task_id, "orchestrator", kind="note",
                text=(f"[spawn_worker] {role} ended without a result {streak} times in a "
                      "row — switching to the next runner in its model class"))
    # Bound total concurrency: the run waits for a free slot. The marker keeps
    # the wait visible — to the human, and to the decider, whose passes would
    # otherwise see "no worker in flight" and spawn duplicates (a live failure:
    # 8 phantom spawns while two other tasks held both slots). _worker_in_flight
    # treats a trailing worker_queued as in flight.
    store.post_message(task_id, "system", kind="worker_queued",
                       text=f"{role} queued — waiting for a free worker slot; do not spawn again")
    return True


def _start_worker(task_id: str, role: str, instruction: str, repo_name,
                  device: Optional[str] = None) -> Optional[asyncio.Task]:
    """Queue a worker now and run it in the background; None if the task was
    paused instead. The actual runner is picked in core.worker.spawn_worker;
    this hands down whether the no-result ladder wants the NEXT runner option."""
    if not _queue_worker(task_id, role):
        return None
    streak_role, streak = store.get_no_result_streak(task_id)
    prefer_next = streak_role == role and streak >= NO_RESULT_SWITCH_AFTER
    return asyncio.create_task(
        _spawn_worker_safe(task_id, role, instruction, repo_name, queued=True,
                           prefer_next_runner=prefer_next, device=device))


async def _spawn_worker_safe(task_id: str, role: str, instruction: str, repo_name,
                             queued: bool = False, prefer_next_runner: bool = False,
                             device: Optional[str] = None):
    """Run a worker, but never let a startup failure (an unknown/hallucinated
    agent name, a clone error, …) vanish into a lost background task and leave
    the task stalled 'active'. Any exception before the worker reports is turned
    into a worker_finished + event, so the orchestrator re-decides."""
    if not queued and not _queue_worker(task_id, role):
        return
    try:
        gate = _get_worker_gate()
        _AWAITING_SLOT[task_id] = _AWAITING_SLOT.get(task_id, 0) + 1
        try:
            await gate.acquire(high=_is_review_role(role))
        finally:
            _release_slot_wait(task_id)
        try:
            lease = await _lease_device(task_id, role, device)
            try:
                await spawn_worker(task_id, role, instruction, repo_name=repo_name,
                                   prefer_next_runner=prefer_next_runner, device=lease)
            finally:
                # However the run ended — finish, crash, timeout, Stop — the
                # device goes back. An agent cannot forget to return it.
                if lease:
                    from . import devices
                    devices.release(lease["device_id"])
        finally:
            gate.release()
    except Exception as exc:  # noqa: BLE001
        logger.exception("spawn_worker failed for task %s (role=%s)", task_id, role)
        store.post_message(task_id, "system", kind="worker_finished",
                           text=f"{role} failed to start: {exc}")
        emit(task_id, "worker_finished")


async def _lease_device(task_id: str, role: str, platform: Optional[str]) -> Optional[dict]:
    """The device this run gets, or None for an agent that needs none. Waits
    (visibly) while every allowed device is taken; the wait counts as queued,
    so the watchdog does not call the task abandoned."""
    from . import devices
    from .roles import ROLES
    wants = list((ROLES.get(role) or {}).get("devices") or [])
    if not wants:
        return None
    platform = platform if platform in wants else wants[0]
    _AWAITING_SLOT[task_id] = _AWAITING_SLOT.get(task_id, 0) + 1
    try:
        lease = await devices.wait_acquire(
            platform, task_id, role,
            on_wait=lambda: store.post_message(
                task_id, "system", kind="note",
                text=f"{role} is waiting for a free {platform} device (see Devices)"))
    finally:
        _release_slot_wait(task_id)
    store.post_message(task_id, "system", kind="note",
                       text=f"{role} got device {lease['name']} ({lease['serial']})")
    return lease


async def _execute(task_id: str, decision: Decision):
    if decision.action == "spawn_worker":
        store.set_status(task_id, "active")
        task = store.get_task(task_id)
        # Claim the cancel event HERE, synchronously, not inside the worker.
        # create_task returns before the coroutine runs its first line, so a
        # Stop landing in that window used to find nothing registered: the task
        # parked, and the worker then started anyway against a task the human
        # had already stopped.
        from . import cancellation
        cancellation.register(task_id, decision.role or "")
        return _start_worker(task_id, decision.role, decision.instruction or "",
                             task.get("repo") if task else None, device=decision.device)
    if decision.action == "spawn_task":
        # Fan out: one child task per repo, each running the normal loop. The
        # parent stays active and waits for their child_finished roll-ups.
        store.set_status(task_id, "active")
        for sub in (decision.subtasks or []):
            child = store.create_task(sub.goal, sub.repo or "", parent_id=task_id)
            store.post_message(
                task_id, "orchestrator", kind="note",
                text=f"[spawn_task] child {child['id']}: {sub.goal} ({sub.repo or 'no repo'})",
            )
            emit(child["id"], "created")
        return None
    if decision.action == "ask_human":
        question = decision.question or decision.why or "needs a human decision"
        store.post_message(task_id, "orchestrator", kind="note",
                           text=f"needs human decision: {question}")
        await _terminate(task_id, "failed", reason=f"needs human decision: {question}")
        return None
    if decision.action == "answer":
        # The deliverable IS the answer: it goes on the thread as the task's
        # result, and the task is done. Nothing was built, so there is nothing
        # for a reviewer to certify.
        store.post_message(task_id, "orchestrator", kind="result", text=decision.text or "")
        await _terminate(task_id, "done")
        return None
    if decision.action == "done":
        await _terminate(task_id, "done")
        return None
    if decision.action == "fail":
        await _terminate(task_id, "failed", reason=decision.reason or decision.why or "")
        return None
    return None  # note / noop: nothing further this pass


def reconcile_on_boot() -> int:
    """Daemon restart is a no-op. This single daemon is the ONLY process that
    ever runs a worker, so a restart always means any in-flight worker task is
    gone — no PID check is needed (unlike the old multi-process pipeline
    system). Any task with an in-flight worker (a worker_started/worker_queued
    with no worker_finished after it — the worker may have posted progress
    notes since, so the thread TAIL alone can't be trusted) is re-driven via a
    synthetic worker_finished event; without it the dispatch guard would wait
    forever for a report from a process that no longer exists.

    Active tasks with no worker in flight (a note, child_finished, a fresh
    created task, …) are stuck with no pending event to wake them. For those
    we queue a synthetic ``continue`` so the next dispatch pass re-evaluates
    them.

    Correction: the worker *process* does not reliably die with the daemon
    (see core.sessions) — so before re-driving anything, kill whatever survived.
    Order matters: re-driving spawns a fresh worker on the same git worktree,
    and two runners writing one worktree is a worse failure than the orphan
    was. A reaper fault must not stop the daemon from booting, hence the guard.

    Returns the number of tasks reconciled."""
    from . import orphans
    try:
        orphans.reap()
    except Exception:  # noqa: BLE001
        logger.exception("orphan reaper failed — surviving workers may still be running")
    # A lease belongs to a running worker, and none survives a restart.
    try:
        from . import devices
        n = devices.clear_stale_leases()
        if n:
            logger.info("devices: released %d lease(s) held across a restart", n)
    except Exception:  # noqa: BLE001
        logger.exception("could not clear stale device leases")

    # Work that closing Sisyphus interrupted picks up where it stopped. A pause
    # of any other kind is still owed what it was waiting for.
    for task in store.list_tasks(status="paused"):
        if task.get("pause_kind") == "closed":
            store.set_status(task["id"], "active", cause="Sisyphus opened again")
            store.post_message(task["id"], "system", kind="note",
                               text="resumed — Sisyphus opened again")

    n = 0
    for task in store.list_tasks(status="active"):
        if _worker_in_flight(task["id"]):
            # A queued spawn dies with the daemon just like a running one.
            store.post_message(
                task["id"], "system", kind="worker_finished",
                text="orphaned by a daemon restart — resuming",
            )
            emit(task["id"], "worker_finished")
            n += 1
        else:
            # Covers the empty-thread case too: a task created just before a
            # crash has no messages yet and no event to wake it.
            emit(task["id"], "continue")
            n += 1
    return n


# ── Stall watchdog ──────────────────────────────────────────────────────
# A task only moves when an event is queued for it, and the queue lives in
# memory. Anything that creates a task without emitting leaves it `active` with
# nothing to wake it — a live review task sat that way for 2h13m, and only an
# unrelated daemon restart rescued it, because reconcile_on_boot ran. Nothing
# structural stops the next caller from making the same mistake, so treat a
# missing event as a fault to recover from rather than one to prevent
# call-site by call-site.

STALL_AFTER_SECONDS = 600
WATCHDOG_INTERVAL_SECONDS = 120


RESUMES_A_PARKED_TASK = ("human_replied", "external")


def pass_blocked_by(task: dict, spontaneous: bool = False,
                    event_type: Optional[str] = None) -> Optional[str]:
    """Why this task is NOT owed an orchestrator pass, or None if it is.

    The single statement of "should the loop act on this". It was previously
    written twice — inline in handle_event and again in find_stalled — and the
    copies had already drifted: find_stalled did not check for pending children,
    so a parent waiting on its fan-out could be reported as stalled and logged as
    a fault.

    ``spontaneous`` is the distinction the two callers genuinely need, and it is
    not cosmetic. A `waiting` task is parked ON PURPOSE, so nothing may wake it
    of its own accord — but a human reply must resume it, and task_reply emits
    `human_replied` WITHOUT first setting the status back to active
    (web/routes.py). So an event-driven pass has to accept a waiting task, while
    a scan must skip it. Collapsing the two would silently kill every
    human-answers-a-question resume.
    """
    if not task or task["status"] in ("done", "failed"):
        return "task missing or already terminal"
    if spontaneous and task["status"] != "active":
        return f"parked as {task['status']} — only an explicit event resumes it"
    # `waiting` means waiting on a HUMAN, so only a human (or an external
    # signal) may restart it. Without this, stopping a task cannot hold: the
    # cancelled worker posts worker_finished on its way out, that event drives
    # a pass, and the orchestrator immediately spawns the next worker.
    if (not spontaneous and task["status"] in ("waiting", "paused")
            and event_type is not None and event_type not in RESUMES_A_PARKED_TASK):
        return f"parked as {task['status']} — {event_type!r} does not resume it"
    # Not just the thread markers: a live session (the worker is genuinely
    # running) or a queued slot (_AWAITING_SLOT) blocks the pass too. The
    # markers alone lie — a worker_queued followed by an OLDER worker_finished
    # reads as "not in flight" while a worker is genuinely queued or live, so
    # the registries are checked first (SIS-83, and the reason the spawn choke
    # point _worker_already_live_or_queued exists).
    live_or_queued = _worker_already_live_or_queued(task["id"])
    if live_or_queued:
        return live_or_queued
    if _children_pending(task["id"]):
        return "waiting on child tasks"
    return None


def find_stalled(stall_after: int = STALL_AFTER_SECONDS) -> list:
    """Active tasks owed a pass that have had no thread activity for
    *stall_after* seconds. ``updated_at`` is bumped by every post_message, so a
    frozen one means genuinely nothing is happening — not merely a quiet worker.
    """
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    stalled = []
    for task in store.list_tasks(status="active"):
        # Only an active task can owe a pass. A done/failed/paused row must
        # never be reported as "created it without emitting" (task-53a4cfda,
        # task-8362ea15: done tasks flagged hours after finishing) — and
        # checking here, before the timestamp parse, is cheaper than not.
        if task["status"] in ("done", "failed", "paused"):
            continue
        try:
            seen = _dt.datetime.fromisoformat(task["updated_at"])
        except (ValueError, KeyError, TypeError):
            continue
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=_dt.timezone.utc)
        if (now - seen).total_seconds() < stall_after:
            continue
        if pass_blocked_by(task, spontaneous=True) is not None:
            continue          # a worker or a child IS running; quiet is not stalled
        stalled.append(task["id"])
    return stalled


def find_abandoned(stall_after: int = STALL_AFTER_SECONDS) -> list:
    """Active tasks whose thread says a worker is running, but whose worker is
    gone and will never report back.

    The stall watchdog deliberately skips anything with a worker in flight, so
    a worker that dies without reporting leaves a task that looks identical to
    one that is merely busy — and stays that way forever, since every pass is a
    no-op while the marker stands. Only a daemon restart clears it, via
    reconcile_on_boot. This is not hypothetical: cancelling a task by killing
    the subprocess (the only way to cancel today) produces exactly this state.

    A live worker holds a session; a dead one does not. That is what separates
    "quietly running a 15-minute Gradle build" from "killed" — the elapsed-time
    check alone cannot, and would abandon the slow build.
    """
    import datetime as _dt
    from . import sessions
    now = _dt.datetime.now(_dt.timezone.utc)
    abandoned = []
    for task in store.list_tasks(status="active"):
        # Terminal and paused tasks are never "a dead worker": a done task must
        # not be flagged hours after it finished (task-53a4cfda, task-8362ea15).
        if task["status"] in ("done", "failed", "paused"):
            continue
        if not _worker_in_flight(task["id"]):
            continue
        if sessions.list_for_task(task["id"]):
            continue          # a session backs it — the worker is alive
        if task["id"] in _AWAITING_SLOT:
            continue          # queued for a slot, not dead — it has not started
        try:
            seen = _dt.datetime.fromisoformat(task["updated_at"])
        except (ValueError, KeyError, TypeError):
            continue
        if seen.tzinfo is None:
            seen = seen.replace(tzinfo=_dt.timezone.utc)
        if (now - seen).total_seconds() < stall_after:
            continue          # may simply not have minted its session yet
        abandoned.append(task["id"])
    return abandoned


def _stall_evidence(task_id: str) -> str:
    """One line naming the last thing a stalled task received and its worker
    state. "Some path created it without emitting" used to be a dead end —
    nothing said WHICH path. Last-message (kind/seq/author/time) plus worker
    state point at the creator instead of guessing at it."""
    thread = store.get_thread(task_id)
    if thread:
        last = thread[-1]
        last_event = (f"last message: {last['kind']} #{last['seq']} by "
                      f"{last['author']} at {last['created_at']}")
    else:
        last_event = "last message: none — the thread is empty"
    worker = _worker_already_live_or_queued(task_id) or "no live or queued worker"
    return f"{last_event}; worker state: {worker}"


def rescue_stalled(stall_after: int = STALL_AFTER_SECONDS) -> int:
    """Queue a `continue` for every stalled task, and close the marker on any
    task whose worker died without reporting. Logs at WARNING: either case
    means work was lost somewhere, and that is worth seeing rather than
    silently papering over."""
    ids = find_stalled(stall_after)
    for task_id in ids:
        logger.warning(
            "watchdog: %s has been active with no worker and no activity for "
            "%ds — queueing `continue`. Some path created it without emitting. "
            "Evidence: %s.",
            task_id, stall_after, _stall_evidence(task_id),
        )
        emit(task_id, "continue")

    for task_id in find_abandoned(stall_after):
        logger.warning(
            "watchdog: %s is marked worker-in-flight but has no session and has "
            "been silent for %ds — its worker died without reporting. Closing "
            "the marker so the task can move.",
            task_id, stall_after,
        )
        store.post_message(
            task_id, "system", kind="worker_finished",
            text="worker vanished without reporting (no live session) — resuming",
        )
        emit(task_id, "worker_finished")
        ids.append(task_id)

    for task in store.list_tasks(status="paused"):
        if task.get("pause_kind") == "budget" and _budget_exceeded(task["id"]) is None:
            resume(task["id"], "budget is available again")
            ids.append(task["id"])
    return len(ids)


async def watchdog_forever(interval: int = WATCHDOG_INTERVAL_SECONDS,
                           stall_after: int = STALL_AFTER_SECONDS) -> None:
    heartbeat.register("watchdog", every=interval, note="guarding stalled tasks")
    while True:
        await asyncio.sleep(interval)
        try:
            rescued = rescue_stalled(stall_after)
            heartbeat.beat("watchdog",
                           note=(f"rescued {rescued}" if rescued else "nothing stalled"))
        except Exception:
            # a watchdog that dies on one bad row stops guarding everything
            logger.warning("watchdog pass failed", exc_info=True)
